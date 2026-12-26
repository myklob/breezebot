"""Tests for indoor temperature source abstraction."""
from __future__ import annotations

import pytest

from nightcool.config import (
    BLESensorConfig,
    IndoorSourceKind,
    IndoorTempConfig,
    NestConfig,
)
from nightcool.sources import (
    BLESource,
    ManualSource,
    SensorFileSource,
    SourceUnavailable,
    make_source,
    read_indoor_with_fallback,
)


def test_manual_source_uses_default_when_state_empty():
    src = ManualSource(reader=lambda: None, default_f=70.0)
    assert src.current_temperature() == 70.0


def test_manual_source_returns_state_value_when_present():
    src = ManualSource(reader=lambda: 68.5, default_f=70.0)
    assert src.current_temperature() == 68.5


def test_sensor_file_reads_float(tmp_path):
    p = tmp_path / "temp.txt"
    p.write_text("72.3\n")
    src = SensorFileSource(p)
    assert src.current_temperature() == 72.3


def test_sensor_file_missing_raises(tmp_path):
    src = SensorFileSource(tmp_path / "missing.txt")
    with pytest.raises(SourceUnavailable):
        src.current_temperature()


def test_sensor_file_non_numeric_raises(tmp_path):
    p = tmp_path / "temp.txt"
    p.write_text("hello")
    with pytest.raises(SourceUnavailable):
        SensorFileSource(p).current_temperature()


def test_ble_source_reads_cache_file(tmp_path):
    p = tmp_path / "ble.txt"
    p.write_text("69.0")
    cfg = BLESensorConfig(mac="aa:bb", cache_file=p)
    assert BLESource(cfg).current_temperature() == 69.0


def test_make_source_dispatches_on_kind(tmp_path):
    cfg_manual = IndoorTempConfig(source=IndoorSourceKind.MANUAL, manual_default_f=70.0)
    assert isinstance(make_source(cfg_manual, lambda: None), ManualSource)

    p = tmp_path / "x.txt"
    p.write_text("70")
    cfg_file = IndoorTempConfig(
        source=IndoorSourceKind.SENSOR_FILE, sensor_file_path=p,
    )
    assert isinstance(make_source(cfg_file, lambda: None), SensorFileSource)


def test_make_source_rejects_incomplete_nest():
    cfg = IndoorTempConfig(source=IndoorSourceKind.NEST)
    with pytest.raises(ValueError):
        make_source(cfg, lambda: None)


def test_read_indoor_with_fallback_returns_provenance(tmp_path):
    p = tmp_path / "missing.txt"
    src = SensorFileSource(p)
    val, name = read_indoor_with_fallback(src, fallback_f=71.5)
    assert val == 71.5
    assert name == "fallback"


# ---- more of the indoor sources' behaviour ----------------------------------------------

import httpx  # noqa: E402

from nightcool.providers.indoor import NestSource  # noqa: E402

from .conftest import mock_client  # noqa: E402


def test_sensor_file_ignores_surrounding_whitespace(tmp_path):
    path = tmp_path / "temp.txt"
    path.write_text("  68.25 \r\n", encoding="utf-8")
    assert SensorFileSource(path).current_temperature() == 68.25


def test_sensor_file_that_is_empty_is_unavailable(tmp_path):
    path = tmp_path / "temp.txt"
    path.write_text("", encoding="utf-8")
    with pytest.raises(SourceUnavailable, match="did not contain a float"):
        SensorFileSource(path).current_temperature()


def test_ble_source_without_a_cache_file_is_unavailable():
    with pytest.raises(SourceUnavailable, match="cache_file not configured"):
        BLESource(BLESensorConfig(mac="aa:bb")).current_temperature()


def test_ble_source_whose_reader_has_not_written_yet_is_unavailable(tmp_path):
    cfg = BLESensorConfig(mac="aa:bb", cache_file=tmp_path / "never-written.txt")
    with pytest.raises(SourceUnavailable, match="cache file missing"):
        BLESource(cfg).current_temperature()


def test_ble_source_with_garbage_in_the_cache_is_unavailable(tmp_path):
    path = tmp_path / "ble.txt"
    path.write_text("--.-", encoding="utf-8")
    with pytest.raises(SourceUnavailable, match="ble cache file .* did not contain a float"):
        BLESource(BLESensorConfig(mac="aa:bb", cache_file=path)).current_temperature()


def test_make_source_builds_ble_and_nest_sources(tmp_path):
    ble = IndoorTempConfig(source="ble", ble=BLESensorConfig(mac="aa:bb", cache_file=tmp_path / "ble.txt"))
    nest = IndoorTempConfig(source="nest", nest=NestConfig(project_id="p"))

    assert isinstance(make_source(ble, lambda: None), BLESource)
    assert isinstance(make_source(nest, lambda: None), NestSource)


@pytest.mark.parametrize(
    "cfg, complaint",
    [
        (IndoorTempConfig(source="sensor_file"), "sensor_file_path required"),
        (IndoorTempConfig(source="ble"), "indoor_temp.ble section required"),
        (IndoorTempConfig(source="nest"), "indoor_temp.nest section required"),
    ],
    ids=["sensor_file", "ble", "nest"],
)
def test_make_source_says_which_setting_is_missing(cfg, complaint):
    with pytest.raises(ValueError, match=complaint):
        make_source(cfg, lambda: None)


def test_manual_source_reads_the_state_each_time():
    readings = iter([None, 68.0, 69.5])
    source = make_source(IndoorTempConfig(manual_default_f=72.0), lambda: next(readings))

    assert [source.current_temperature() for _ in range(3)] == [72.0, 68.0, 69.5]


def test_fallback_is_not_used_when_the_source_works(tmp_path):
    path = tmp_path / "temp.txt"
    path.write_text("66.6", encoding="utf-8")
    assert read_indoor_with_fallback(SensorFileSource(path), fallback_f=71.5) == (66.6, "SensorFileSource")


def test_fallback_is_logged_with_the_reason(tmp_path, caplog):
    read_indoor_with_fallback(SensorFileSource(tmp_path / "missing.txt"), fallback_f=71.5)
    assert "sensor file missing" in caplog.text
    assert "71.5" in caplog.text


# Nest (Google Smart Device Management), with the HTTP exchange faked.

NEST = NestConfig(
    project_id="project-1", client_id="client-1", client_secret="client-secret-1",
    refresh_token="refresh-1", device_id="device-1",
)
TOKEN_URL = "https://oauth2.googleapis.com/token"
DEVICE_URL = (
    "https://smartdevicemanagement.googleapis.com/v1/enterprises/project-1/devices/device-1"
)


def thermostat(celsius: float | None) -> httpx.Response:
    traits = {} if celsius is None else {
        "sdm.devices.traits.Temperature": {"ambientTemperatureCelsius": celsius}
    }
    return httpx.Response(200, json={"name": "enterprises/project-1/devices/device-1", "traits": traits})


class FakeGoogle:
    """The token endpoint and the device endpoint."""

    def __init__(self, *device_responses: httpx.Response) -> None:
        self.requests: list[httpx.Request] = []
        self.device_responses = list(device_responses)
        self.token_response: httpx.Response | Exception | None = None
        self.tokens_issued = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == TOKEN_URL:
            if isinstance(self.token_response, Exception):
                raise self.token_response
            if self.token_response is not None:
                return self.token_response
            self.tokens_issued += 1
            return httpx.Response(200, json={"access_token": f"access-{self.tokens_issued}"})
        assert str(request.url) == DEVICE_URL
        if len(self.device_responses) > 1:
            return self.device_responses.pop(0)
        return self.device_responses[0]

    def source(self, cfg: NestConfig = NEST) -> NestSource:
        return NestSource(cfg, client=mock_client(self))

    def calls(self) -> list[str]:
        return ["token" if str(r.url) == TOKEN_URL else "device" for r in self.requests]


def test_nest_reads_the_thermostat_and_converts_to_fahrenheit():
    google = FakeGoogle(thermostat(21.5))

    assert google.source().current_temperature() == pytest.approx(70.7)

    token_request, device_request = google.requests
    assert google.calls() == ["token", "device"]
    assert dict(httpx.QueryParams(token_request.content.decode())) == {
        "client_id": "client-1",
        "client_secret": "client-secret-1",
        "refresh_token": "refresh-1",
        "grant_type": "refresh_token",
    }
    assert device_request.headers["Authorization"] == "Bearer access-1"


def test_nest_reuses_its_access_token_for_the_next_reading():
    google = FakeGoogle(thermostat(20.0), thermostat(19.0))
    source = google.source()

    assert [source.current_temperature(), source.current_temperature()] == [68.0, pytest.approx(66.2)]
    assert google.calls() == ["token", "device", "device"]


def test_nest_gets_a_new_token_when_the_old_one_has_expired():
    google = FakeGoogle(thermostat(20.0), httpx.Response(401), thermostat(22.0))
    source = google.source()
    source.current_temperature()

    assert source.current_temperature() == pytest.approx(71.6)
    assert google.calls() == ["token", "device", "device", "token", "device"]
    assert google.requests[-1].headers["Authorization"] == "Bearer access-2"


@pytest.mark.parametrize("missing", ["project_id", "client_id", "client_secret", "refresh_token", "device_id"])
def test_nest_with_incomplete_settings_is_unavailable_without_calling_google(missing):
    google = FakeGoogle(thermostat(20.0))
    cfg = NEST.model_copy(update={missing: None})

    with pytest.raises(SourceUnavailable, match=f"nest config missing fields: {missing}"):
        google.source(cfg).current_temperature()
    assert google.requests == []


@pytest.mark.parametrize("status", [403, 404, 500, 503])
def test_nest_device_api_error_is_unavailable(status):
    google = FakeGoogle(httpx.Response(status))
    with pytest.raises(SourceUnavailable, match="nest API error"):
        google.source().current_temperature()


def test_nest_still_unauthorized_after_a_new_token_is_unavailable():
    google = FakeGoogle(httpx.Response(401))
    with pytest.raises(SourceUnavailable, match="nest API error"):
        google.source().current_temperature()
    assert google.calls() == ["token", "device", "token", "device"]


def test_nest_thermostat_without_a_temperature_is_unavailable():
    google = FakeGoogle(thermostat(None))
    with pytest.raises(SourceUnavailable, match="missing ambientTemperatureCelsius"):
        google.source().current_temperature()


@pytest.mark.parametrize(
    "token_response",
    [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(503),
        httpx.ConnectError("network is unreachable"),
        httpx.Response(200, json={"error": "unsupported_grant_type"}),
        httpx.Response(200, text="<html>Sign in to this network</html>"),
    ],
    ids=["revoked refresh token", "google down", "offline", "no token in the answer", "captive portal"],
)
def test_nest_that_cannot_get_a_token_is_unavailable_so_the_fallback_applies(token_response):
    google = FakeGoogle(thermostat(20.0))
    google.token_response = token_response

    assert read_indoor_with_fallback(google.source(), fallback_f=71.0) == (71.0, "fallback")
    assert google.calls() == ["token"]


def test_nest_device_answer_that_is_not_json_is_unavailable():
    google = FakeGoogle(httpx.Response(200, text="<html>Sign in to this network</html>"))
    with pytest.raises(SourceUnavailable, match="nest API error"):
        google.source().current_temperature()


def test_nest_recovers_once_google_answers_again():
    google = FakeGoogle(thermostat(20.0))
    source = google.source()
    google.token_response = httpx.Response(503)
    assert read_indoor_with_fallback(source, fallback_f=71.0) == (71.0, "fallback")

    google.token_response = None

    assert read_indoor_with_fallback(source, fallback_f=71.0) == (68.0, "NestSource")


def test_nest_network_trouble_reading_the_device_is_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "access-1"})
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(SourceUnavailable, match="nest API error"):
        NestSource(NEST, client=mock_client(handler)).current_temperature()


def test_nest_without_a_client_makes_its_own_requests(fake_http):
    google = FakeGoogle(thermostat(21.5))
    fake_http.handler = google

    assert NestSource(NEST).current_temperature() == pytest.approx(70.7)
    assert google.calls() == ["token", "device"]


def test_old_import_path_is_the_same_sources():
    from nightcool import sources as old
    from nightcool.providers import indoor as new

    for name in ("BLESource", "IndoorTempSource", "ManualSource", "NestSource", "SensorFileSource",
                 "SourceUnavailable", "make_source", "read_indoor_with_fallback"):
        assert getattr(old, name) is getattr(new, name)


# ---- sensors that fail quietly -------------------------------------------------------------


def _sensor(kind: str, path, **options):
    if kind == "file":
        return SensorFileSource(path, **options)
    return BLESource(BLESensorConfig(mac="aa:bb", cache_file=path), **options)


@pytest.mark.parametrize("kind", ["file", "ble"])
@pytest.mark.parametrize("text", ["nan", "inf", "-inf", "-999", "1e9"])
def test_a_number_that_is_no_temperature_is_unavailable(tmp_path, kind, text):
    path = tmp_path / "temp.txt"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SourceUnavailable, match="isn't a temperature"):
        _sensor(kind, path).current_temperature()


@pytest.mark.parametrize("kind", ["file", "ble"])
def test_a_path_that_cannot_be_read_is_unavailable(tmp_path, kind):
    with pytest.raises(SourceUnavailable, match="can't be read"):
        _sensor(kind, tmp_path).current_temperature()       # A folder.


@pytest.mark.parametrize("kind", ["file", "ble"])
def test_a_reading_goes_out_of_date_when_nobody_writes_it(tmp_path, kind):
    path = tmp_path / "temp.txt"
    path.write_text("78", encoding="utf-8")
    written = path.stat().st_mtime

    def reading_after(hours: float, max_age_hours: float = 12):
        source = _sensor(
            kind, path, max_age_hours=max_age_hours, wall_clock=lambda: written + hours * 3600
        )
        return source.current_temperature(), source.concern

    assert reading_after(1) == (78.0, None)
    temperature, concern = reading_after(3)      # Perhaps it only writes changes.
    assert temperature == 78.0 and "last written 3 hours ago" in concern
    with pytest.raises(SourceUnavailable, match="last written 13 hours ago"):
        reading_after(13)
    with pytest.raises(SourceUnavailable, match="21 days ago"):
        reading_after(21 * 24)
    assert reading_after(21 * 24, max_age_hours=0) == (78.0, None)      # 0: never too old.


def test_a_reading_says_when_it_was_taken(tmp_path):
    path = tmp_path / "temp.txt"
    path.write_text("78", encoding="utf-8")
    source = SensorFileSource(path)
    source.current_temperature()
    assert source.measured_at.timestamp() == pytest.approx(path.stat().st_mtime, abs=0.001)
