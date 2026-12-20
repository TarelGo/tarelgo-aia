"""atlas offline tests: cache, rate limiter, provider adapters, deep links."""
import json
import time

import pytest

OSM_SEARCH = [{"display_name": "Ice rink in Gorky Park, Moscow, Russia",
               "lat": "55.7297", "lon": "37.6019"}]


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------
def test_search_caches_second_call(at, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(OSM_SEARCH)})
    ok, first = at.places_search({"query": "ice rink"})
    assert ok is True and first["cached"] is False
    ok, second = at.places_search({"query": "ice rink"})
    assert ok is True and second["cached"] is True
    assert len(ctx.http_calls) == 1            # the provider was hit once
    assert second["results"][0]["name"].startswith("Ice rink")
    assert at.TARELGO.cache_hits == 1


def test_cache_ttl_expiry(at, ctx):
    ctx._cfg["atlas_cache_ttl_min"] = "0"       # cache off
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(OSM_SEARCH)})
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(OSM_SEARCH)})
    at.places_search({"query": "ice rink"})
    at.places_search({"query": "ice rink"})
    assert len(ctx.http_calls) == 2


def test_cache_eviction_keeps_fresh(at, ctx):
    for i in range(at.CACHE_MAX + 10):
        at.TARELGO.cache_put(f"k{i}", {"i": i})
    at.TARELGO.cache_put("fresh", {"x": 1})
    store = json.load(open(ctx.data_path("cache.json"), encoding="utf-8"))
    assert len(store) <= at.CACHE_MAX
    assert "fresh" in store


# ---------------------------------------------------------------------------
# rate limiter
# ---------------------------------------------------------------------------
def test_rate_limiter_refuses(at, ctx):
    ctx._cfg["atlas_rate_per_min"] = "2"
    for _ in range(2):
        at.TARELGO.rate_check("osm")
    try:
        at.TARELGO.rate_check("osm")
        raised = False
    except RuntimeError as exc:
        raised = "rate limit" in str(exc)
    assert raised
    assert at.TARELGO.stats["limited"] == 1


def test_rate_limiter_window_slides(at, ctx):
    ctx._cfg["atlas_rate_per_min"] = "1"
    at.TARELGO.rate_check("osm")
    # age out the window
    at.TARELGO.calls["osm"][0] -= at.RATE_WINDOW_S + 1
    at.TARELGO.rate_check("osm")  # must pass: the aged entry no longer counts
    assert len(at.TARELGO.calls["osm"]) == 1  # the window keeps fresh entries only


# ---------------------------------------------------------------------------
# provider adapters
# ---------------------------------------------------------------------------
def test_osm_search_sends_user_agent(at, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(OSM_SEARCH)})
    ok, card = at.places_search({"query": "ice rink"})
    assert ok is True and card["count"] == 1
    headers = ctx.http_calls[0]["headers"]
    assert headers["User-Agent"].startswith("TarelGo-AIA-atlas")
    assert "nominatim.openstreetmap.org" in ctx.http_calls[0]["url"]
    assert card["results"][0]["address"].endswith("Russia")


def test_osm_nearby_overpass_sorted_by_distance(at, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"elements": [
        {"tags": {"name": "Far ice rink", "amenity": "ice_rink"},
         "lat": 55.8, "lon": 37.7},
        {"tags": {"name": "Near ice rink"}, "lat": 55.75, "lon": 37.62}]})})
    ok, card = at.places_nearby({"near": "55.75,37.62", "category": "amenity",
                                 "value": "ice_rink"})
    assert ok is True and card["count"] == 2
    d = [r["distance_m"] for r in card["results"]]
    assert d == sorted(d)                      # nearest first
    assert "overpass-api.de" in ctx.http_calls[0]["url"]
    body = json.loads(ctx.http_calls[0]["body"])
    assert "amenity=ice_rink" in body["data"] and "around:600" in body["data"]


def test_nearby_needs_point(at):
    ok, payload = at.places_nearby({})
    assert ok is False and "params.near" in payload


def test_osrm_route(at, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(
        {"routes": [{"distance": 4200, "duration": 660}]})})
    ok, card = at.maps_route({"from": "55.75,37.62", "to": "55.73,37.60",
                              "mode": "walking"})
    assert ok is True
    assert card["distance_m"] == 4200 and card["duration_s"] == 660
    assert "router.project-osrm.org" in ctx.http_calls[0]["url"]
    assert "/foot/" in ctx.http_calls[0]["url"]     # walking profile


def test_route_geocodes_addresses_first(at, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(OSM_SEARCH)})   # geocode from
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(OSM_SEARCH)})   # geocode to
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(
        {"routes": [{"distance": 1000, "duration": 200}]})})
    ok, card = at.maps_route({"from": "Ice rink in Gorky Park", "to": "Tverskaya 1"})
    assert ok is True and card["provider"] == "osm"
    assert len(ctx.http_calls) == 3


def test_route_bad_mode(at):
    ok, payload = at.maps_route({"from": "55.75,37.62", "to": "55.73,37.60",
                                 "mode": "teleport"})
    assert ok is False and "driving, walking, bike" in payload


def test_mapbox_route(at, ctx):
    ctx._cfg["atlas_provider"] = "mapbox"
    ctx._secrets["ATLAS_MAPBOX_TOKEN"] = "mbtok"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(
        {"routes": [{"distance": 5200, "duration": 800}]})})
    ok, card = at.maps_route({"from": "55.75,37.62", "to": "55.73,37.60"})
    assert ok is True and card["provider"] == "mapbox"
    assert "api.mapbox.com" in ctx.http_calls[0]["url"]
    assert "access_token=mbtok" in ctx.http_calls[0]["url"]


def test_google_places(at, ctx):
    ctx._cfg["atlas_provider"] = "google"
    ctx._secrets["ATLAS_GOOGLE_KEY"] = "gkey"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"places": [
        {"displayName": {"text": "Tverskaya 1"}, "formattedAddress": "Moscow, Tverskaya, 1",
         "location": {"latitude": 55.76, "longitude": 37.61}}]})})
    ok, card = at.places_search({"query": "address", "near": "55.75,37.62"})
    assert ok is True and card["results"][0]["name"] == "Tverskaya 1"
    assert ctx.http_calls[0]["headers"]["X-Goog-Api-Key"] == "gkey"
    assert "places.googleapis.com" in ctx.http_calls[0]["url"]


def test_amap_search(at, ctx):
    ctx._cfg["atlas_provider"] = "amap"
    ctx._secrets["ATLAS_AMAP_KEY"] = "akey"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"pois": [
        {"name": "外滩", "address": "上海市黄浦区", "location": "121.49,31.24"}]})})
    ok, card = at.places_search({"query": "外滩"})
    assert ok is True and card["results"][0]["name"] == "外滩"
    assert "restapi.amap.com" in ctx.http_calls[0]["url"]


def test_yandex_geocode(at, ctx):
    ctx._cfg["atlas_provider"] = "yandex"
    ctx._secrets["ATLAS_YANDEX_KEY"] = "ykey"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"response": {
        "GeoObjectCollection": {"featureMember": [{"GeoObject": {
            "metaDataProperty": {"GeocoderMetaData": {"text": "Moscow, Tverskaya, 1"}},
            "Point": {"pos": "37.610357 55.761574"}}}]}}})})
    ok, card = at.maps_geocode({"query": "Tverskaya 1"})
    assert ok is True and card["provider"] == "yandex"
    assert card["lat"] == "55.761574" and card["lon"] == "37.610357"
    assert "apikey=ykey" in ctx.http_calls[0]["url"]


def test_2gis_search(at, ctx):
    ctx._cfg["atlas_provider"] = "2gis"
    ctx._secrets["ATLAS_2GIS_KEY"] = "gkey2"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"result": {"items": [
        {"name": "Store", "address_name": "Lenina Street", "geometry": {"center": "37.6,55.75"}}]}})})
    ok, card = at.places_search({"query": "store"})
    assert ok is True and card["results"][0]["address"] == "Lenina Street"
    assert "catalog.api.2gis.com" in ctx.http_calls[0]["url"]


def test_missing_key_clean_error(at, ctx):
    ctx._cfg["atlas_provider"] = "google"
    ok, payload = at.places_search({"query": "x"})
    assert ok is False and "missing secret" in payload


def test_unknown_provider(at, ctx):
    ctx._cfg["atlas_provider"] = "here"
    ok, payload = at.places_search({"query": "x"})
    assert ok is False and "unknown maps provider here" in payload


# ---------------------------------------------------------------------------
# deep links — offline, no quota
# ---------------------------------------------------------------------------
def test_maps_link_providers_offline(at, ctx):
    before = len(ctx.http_calls)
    for prov, dom in [("osm", "openstreetmap.org"), ("google", "google.com/maps"),
                      ("yandex", "yandex.ru/maps"), ("2gis", "2gis.ru"),
                      ("amap", "uri.amap.com"), ("mapbox", "mapbox.com")]:
        ok, card = at.maps_link({"lat": 55.75, "lon": 37.62, "provider": prov,
                                 "name": "Point"})
        assert ok is True and dom in card["url"], prov
    assert len(ctx.http_calls) == before        # zero network


def test_maps_link_needs_coords(at):
    ok, payload = at.maps_link({"provider": "osm"})
    assert ok is False and "params.lat" in payload


# ---------------------------------------------------------------------------
# lifecycle / stamp
# ---------------------------------------------------------------------------
def test_on_load_line(at, ctx):
    at.on_load(ctx)
    joined = " ".join(m for _, m in ctx.logs)
    assert "osm" in joined and "FINDS" in joined and "web-eye" in joined


def test_stamp_and_stats(at, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps(OSM_SEARCH)})
    at.places_search({"query": "ice rink"})
    assert all(a.get("stamp") == "tarelgo:atlas:v1" for a in ctx.audit_lines())
    assert at.TARELGO.stats["search"] == 1
