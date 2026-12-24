"""Tests for the US Census geocoder integration."""
from __future__ import annotations

import httpx
import pytest

from nightcool.geocode import GeocodeError, geocode


def test_geocode_parses_first_match():
    payload = {
        "result": {
            "addressMatches": [
                {
                    "matchedAddress": "1600 PENNSYLVANIA AVE NW, WASHINGTON, DC, 20500",
                    "coordinates": {"x": -77.0365, "y": 38.8977},
                }
            ]
        }
    }
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    r = geocode("1600 Pennsylvania Ave NW", client=client)
    assert r.latitude == pytest.approx(38.8977)
    assert r.longitude == pytest.approx(-77.0365)
    assert "PENNSYLVANIA" in r.matched_address


def test_geocode_no_match_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"addressMatches": []}})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(GeocodeError, match="No match"):
        geocode("nowhere at all", client=client)


def test_geocode_http_error_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(GeocodeError, match="failed"):
        geocode("anywhere", client=client)


# ---- more of the geocoder's behaviour ---------------------------------------------------


MATCH = {
    "matchedAddress": "1 MAIN ST, DENVER, CO, 80202",
    "coordinates": {"x": -104.99, "y": 39.74},
}


def answering(response: httpx.Response, seen: list[httpx.Request] | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return response

    return httpx.Client(transport=httpx.MockTransport(handler))


def matches(*found: dict) -> httpx.Response:
    return httpx.Response(200, json={"result": {"addressMatches": list(found)}})


def test_geocode_asks_the_census_geocoder_for_json():
    seen: list[httpx.Request] = []

    geocode("1 Main St, Denver CO", client=answering(matches(MATCH), seen))

    (request,) = seen
    assert request.url.host == "geocoding.geo.census.gov"
    assert request.url.path == "/geocoder/locations/onelineaddress"
    assert dict(request.url.params) == {
        "address": "1 Main St, Denver CO",
        "benchmark": "Public_AR_Current",
        "format": "json",
    }


def test_geocode_result_has_latitude_from_y_and_longitude_from_x():
    result = geocode("1 Main St, Denver CO", client=answering(matches(MATCH)))
    assert (result.latitude, result.longitude) == (39.74, -104.99)
    assert result.matched_address == "1 MAIN ST, DENVER, CO, 80202"


def test_geocode_takes_the_first_of_several_matches():
    other = {"matchedAddress": "1 MAIN ST, DENVER, IA, 50622", "coordinates": {"x": -92.33, "y": 42.67}}
    result = geocode("1 Main St, Denver", client=answering(matches(MATCH, other)))
    assert result.matched_address == "1 MAIN ST, DENVER, CO, 80202"


def test_geocode_match_without_a_tidy_address_keeps_what_was_typed():
    result = geocode("1 Main St", client=answering(matches({"coordinates": {"x": -104.99, "y": 39.74}})))
    assert result.matched_address == "1 Main St"


def test_geocode_accepts_coordinates_sent_as_text():
    result = geocode("1 Main St", client=answering(matches({"coordinates": {"x": "-104.99", "y": "39.74"}})))
    assert (result.latitude, result.longitude) == (39.74, -104.99)


@pytest.mark.parametrize(
    "broken",
    [
        {"matchedAddress": "1 MAIN ST"},
        {"matchedAddress": "1 MAIN ST", "coordinates": {"x": -104.99}},
        {"matchedAddress": "1 MAIN ST", "coordinates": {"x": "west", "y": "north"}},
        {"matchedAddress": "1 MAIN ST", "coordinates": {"x": None, "y": None}},
    ],
    ids=["no coordinates", "no latitude", "not numbers", "nulls"],
)
def test_geocode_match_it_cannot_read_is_a_geocode_error(broken):
    with pytest.raises(GeocodeError, match="Malformed Census response"):
        geocode("1 Main St", client=answering(matches(broken)))


@pytest.mark.parametrize(
    "payload",
    [{}, {"result": None}, {"result": {}}, {"result": {"addressMatches": None}}],
    ids=["empty", "null result", "no matches key", "null matches"],
)
def test_geocode_answer_with_no_matches_in_any_shape_is_no_match(payload):
    with pytest.raises(GeocodeError, match="No match for address: '1 Main St'"):
        geocode("1 Main St", client=answering(httpx.Response(200, json=payload)))


def test_geocode_answer_that_is_not_json_is_a_geocode_error():
    page = httpx.Response(200, text="<html><body>Service temporarily unavailable</body></html>")
    with pytest.raises(GeocodeError, match="Census Geocoder request failed"):
        geocode("1 Main St", client=answering(page))


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("network is unreachable"), httpx.ReadTimeout("timed out")],
    ids=["offline", "timeout"],
)
def test_geocode_network_trouble_is_a_geocode_error(error):
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(GeocodeError, match="Census Geocoder request failed"):
        geocode("1 Main St", client=client)


def test_geocode_leaves_a_client_it_was_given_open():
    client = answering(matches(MATCH))
    geocode("1 Main St", client=client)
    assert not client.is_closed


def test_geocode_without_a_client_makes_its_own_request(fake_http):
    fake_http.handler = lambda request: matches(MATCH)

    result = geocode("1 Main St, Denver CO")

    assert result.latitude == 39.74
    assert fake_http.requests[0].url.params["address"] == "1 Main St, Denver CO"


def test_old_import_path_is_the_same_geocoder():
    from nightcool import geocode as old
    from nightcool.providers import geocode as new

    assert old.geocode is new.geocode
    assert old.GeocodeError is new.GeocodeError
    assert old.GeocodeResult is new.GeocodeResult
