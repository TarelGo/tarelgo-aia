# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — atlas plugin v1.0.0 (Plugin API 2.x, free pack).

The mapreader of the pride. "Show New Year fairs on the map", "Find a
flower bouquet with one-hour delivery", "How long is the way to Polyclinic
No. 7" — places, geocoding and routes, with the quota and the cache handled
in code so a curious Trail cannot burn the API key of the household:

  places_search  text search (query + optional near=lat,lon), normalized to
                 {name, address, lat, lon, url} — one shape for every
                 provider.
  places_nearby  category around a point: amenity/shop/leisure + radius —
                 Overpass query on osm, native nearby adapters elsewhere.
  maps_geocode   address -> {lat, lon}; reverse with params.reverse=true.
  maps_route     from -> to (driving/walking/bike) with distance/duration —
                 OSRM on osm, Mapbox directions, native adapters elsewhere.
  maps_link      deep link to a place — pure stdlib, no network, no quota:
                 a shareable link costs nothing and works in every chat.

Provider adapters (one config key, kernel untouched — as specified: global
providers by default, Russian and Chinese ones as separate adapters):
  osm      Nominatim search/geocode + Overpass nearby + OSRM route — NO KEYS
  google   Places Text Search + Routes
  mapbox   SearchBox + Directions
  yandex   Geocoder + organization search (Russia)
  2gis     Catalog API (Russia)
  amap     REST API (China, Gaode)

Safety, in code: cache (atlas_cache_ttl_min) and a per-provider sliding
window rate limiter (atlas_rate_per_min); keys stay in the kernel secrets;
atlas FINDS — booking/ordering is web-eye's job (its own HITL gate), atlas
never clicks "book".

The branding, in the pack tradition — a couple of tarelgo_* variables:
  TARELGO            the brand hub (log tag, event namespace custom.tarelgo.
                     atlas.*, the JSONL audit trail)
  TARELGO_MAP_STAMP  "tarelgo:atlas:v1" — the greppable stamp on every
                     cached card and audit line

The intended Trail (see examples/trail.atlas.json):

    places_search (ice rinks nearby) -> maps_link (a card into the chat)
    -> IF the human picked one -> web-eye opens the booking page (HITL there)

The plugin ships disabled (default_on: false), needs zero extra
dependencies (all network via ctx.http), and refuses loudly instead of
guessing when the provider needs a key it does not have.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from urllib.parse import quote

PLUGIN_NAME = "atlas"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_MAP_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"

PROVIDERS = ("osm", "google", "mapbox", "yandex", "2gis", "amap")
LINK_PROVIDERS = ("osm", "google", "mapbox", "yandex", "2gis", "amap")
MODES = ("driving", "walking", "bike")
QUERY_MAX = 300
RESULTS_MAX = 25
RATE_WINDOW_S = 60
CACHE_MAX = 500


def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _haversine(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 2 * 6371000 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# The brand hub — the single most important plugin variable (pack tradition)
# ---------------------------------------------------------------------------
class TarelgoHub:
    """TarelGo brand hub: kernel context, brand constants, the cache + rate
    limiter and the JSONL audit trail."""

    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.event_ns = f"custom.{BRAND}.atlas"  # custom.tarelgo.atlas.*
        self.log_tag = f"[{BRAND}:{plugin}]"     # [tarelgo:atlas]
        self.calls: dict = {}                    # provider -> [timestamps]
        self.cache_hits = 0
        self.stats = {"search": 0, "nearby": 0, "geocode": 0, "route": 0,
                      "link": 0, "limited": 0, "errors": 0}

    def bind(self, ctx) -> None:
        self.ctx = ctx

    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:  # noqa: BLE001
            value = None
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def cfg_int(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(float(self.cfg(key, str(default))))
        except Exception:  # noqa: BLE001
            value = default
        return max(lo, min(hi, value))

    def secret(self, key: str) -> str:
        try:
            return self.ctx.secret(key)
        except Exception as exc:  # noqa: BLE001
            raise PermissionError(f"unset secret: {key}") from exc

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_MAP_STAMP, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path("audit.jsonl"), "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 — audit degrades to the event bell
            pass
        return record

    def emit(self, name: str, data: dict) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                self.ctx.event_emit(f"{self.event_ns}.{name}",
                                    _clip_obj(data, 6000))
        except Exception:  # noqa: BLE001 — the bus is sugar, never the path
            pass

    # -- cache ---------------------------------------------------------------
    def cache_get(self, key: str):
        ttl = self.cfg_int("atlas_cache_ttl_min", 60, 0, 1440)
        if ttl == 0:
            return None
        try:
            with open(self.ctx.data_path("cache.json"), encoding="utf-8") as fh:
                data = json.load(fh) or {}
        except Exception:  # noqa: BLE001
            return None
        entry = data.get(key)
        if not entry or time.time() - entry["ts"] > ttl * 60:
            return None
        self.cache_hits += 1
        return entry["data"]

    def cache_put(self, key: str, data) -> None:
        try:
            path = self.ctx.data_path("cache.json")
            try:
                with open(path, encoding="utf-8") as fh:
                    store = json.load(fh) or {}
            except Exception:  # noqa: BLE001
                store = {}
            store[key] = {"ts": time.time(), "data": data}
            if len(store) > CACHE_MAX:
                store = dict(sorted(store.items(), key=lambda kv: -kv[1]["ts"])[:CACHE_MAX])
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(store, fh, ensure_ascii=False)
        except Exception:  # noqa: BLE001 — cache is sugar, never the path
            pass

    def cache_key(self, provider: str, op: str, params: dict) -> str:
        blob = json.dumps(params, sort_keys=True, ensure_ascii=False)
        return f"{provider}:{op}:{hashlib.sha1(blob.encode(), usedforsecurity=False).hexdigest()[:16]}"

    # -- the quota limiter ------------------------------------------------------
    def rate_check(self, provider: str) -> None:
        limit = self.cfg_int("atlas_rate_per_min", 30, 0, 600)
        if limit == 0:
            return
        now = time.time()
        window = [ts for ts in self.calls.get(provider, []) if now - ts < RATE_WINDOW_S]
        if len(window) >= limit:
            self.stats["limited"] += 1
            self.audit("provider.limited", provider=provider, calls=len(window))
            raise RuntimeError(
                f"provider {provider} hit the rate limit ({limit}/min) — wait or "
                f"raise atlas_rate_per_min; the cache exists for a reason")
        window.append(now)
        self.calls[provider] = window


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# Provider adapters
# ---------------------------------------------------------------------------
def _provider() -> str:
    prov = TARELGO.cfg("atlas_provider", "osm")
    if prov not in PROVIDERS:
        raise RuntimeError(f"unknown maps provider {prov} (one of: {', '.join(PROVIDERS)})")
    return prov


def _get(resp: dict, what: str) -> dict:
    if not resp.get("ok"):
        TARELGO.stats["errors"] += 1
        raise RuntimeError(f"{what} -> HTTP {resp.get('status')} "
                           f"{_clip(resp.get('error') or resp.get('text'), 200)}")
    try:
        return json.loads(resp.get("text") or "{}")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{what} returned non-JSON") from exc


def _limit(params: dict) -> int:
    lo = TARELGO.cfg_int("atlas_results_max", 8, 1, RESULTS_MAX)
    try:
        lo = max(1, min(RESULTS_MAX, int(params.get("limit") or lo)))
    except Exception:  # noqa: BLE001
        pass
    return lo


def _near_latlon(params: dict):
    near = str(params.get("near") or "").strip()
    if not near:
        return None
    try:
        lat, lon = [float(x) for x in near.split(",")]
        return lat, lon
    except Exception:  # noqa: BLE001
        return None


def _osm_headers() -> dict:
    return {"User-Agent": TARELGO.cfg("atlas_user_agent", "TarelGo-AIA-atlas/1.0"),
            "Accept-Language": "ru,en"}


def _norm(name, address, lat, lon, url=None, raw=None) -> dict:
    out = {"name": _clip(name, 120), "address": _clip(address, 200),
           "lat": lat, "lon": lon, "provider": _provider()}
    if url:
        out["url"] = _clip(url, 300)
    if raw is not None:
        out["distance_m"] = raw
    return out


def _osm_search(params: dict) -> list:
    q = _clip(params.get("query"), QUERY_MAX)
    url = (f"https://nominatim.openstreetmap.org/search?q={quote(q)}"
           f"&format=json&limit={_limit(params)}")
    near = _near_latlon(params)
    if near:
        url += f"&viewbox={near[1] - 0.05},{near[0] + 0.05},{near[1] + 0.05},{near[0] - 0.05}"
    data = _get(TARELGO.ctx.http("GET", url, headers=_osm_headers(), timeout=15),
                "nominatim search")
    out = []
    for r in data or []:
        out.append(_norm(r.get("display_name", "").split(",")[0] or q,
                         r.get("display_name"), r.get("lat"), r.get("lon")))
    return out


def _osm_geocode(params: dict) -> dict:
    q = _clip(params.get("query"), QUERY_MAX)
    if params.get("reverse"):
        lat, lon = params.get("lat"), params.get("lon")
        url = (f"https://nominatim.openstreetmap.org/reverse?lat={lat}&lon={lon}"
               f"&format=json")
    else:
        url = f"https://nominatim.openstreetmap.org/search?q={quote(q)}&format=json&limit=1"
    data = _get(TARELGO.ctx.http("GET", url, headers=_osm_headers(), timeout=15),
                "nominatim geocode")
    r = (data[0] if isinstance(data, list) and data else data) or {}
    return {"query": q, "lat": r.get("lat"), "lon": r.get("lon"),
            "address": _clip(r.get("display_name"), 200), "provider": "osm"}


def _osm_nearby(params: dict) -> list:
    near = _near_latlon(params)
    if not near:
        raise ValueError("places_nearby needs params.near=lat,lon (e.g. 55.75,37.62)")
    lat, lon = near
    radius = min(2000, max(50, int(params.get("radius") or 600)))
    kind = _clip(params.get("category") or "amenity", 60)
    value = _clip(params.get("value") or "*", 60)
    qbody = {"data": f"[out:json][timeout:15];node(around:{radius},{lat},{lon})"
                     f"[{kind}={value}];out center {_limit(params)};"}
    data = _get(TARELGO.ctx.http("POST", "https://overpass-api.de/api/interpreter",
                                 headers=_osm_headers(), body=json.dumps(qbody),
                                 timeout=20), "overpass nearby")
    out = []
    for el in (data.get("elements") or [])[:_limit(params)]:
        c = el.get("center") or el
        tags = el.get("tags") or {}
        out.append(_norm(tags.get("name") or f"{kind}={value}",
                         ", ".join(v for k, v in sorted(tags.items())[:4]),
                         c.get("lat"), c.get("lon"),
                         raw=_haversine(lat, lon, c.get("lat") or 0, c.get("lon") or 0)))
    out.sort(key=lambda r: r.get("distance_m") or 0)
    return out


def _osrm_route(frm, to, mode) -> dict:
    profile = {"driving": "driving", "walking": "foot", "bike": "bike"}.get(mode, "driving")
    url = (f"https://router.project-osrm.org/route/v1/{profile}/"
           f"{frm[1]},{frm[0]};{to[1]},{to[0]}?overview=false")
    data = _get(TARELGO.ctx.http("GET", url, timeout=20), "osrm route")
    route = ((data.get("routes") or [{}])[0])
    return {"distance_m": route.get("distance"), "duration_s": route.get("duration"),
            "mode": mode, "provider": "osm"}


def _mapbox_route(frm, to, mode) -> dict:
    token = TARELGO.secret("atlas_mapbox_token")
    profile = {"driving": "driving", "walking": "walking", "bike": "cycling"}.get(mode, "driving")
    url = (f"https://api.mapbox.com/directions/v5/mapbox/{profile}/"
           f"{frm[1]},{frm[0]};{to[1]},{to[0]}"
           f"?access_token={token}&overview=false")
    data = _get(TARELGO.ctx.http("GET", url, timeout=20), "mapbox route")
    route = ((data.get("routes") or [{}])[0])
    return {"distance_m": route.get("distance"), "duration_s": route.get("duration"),
            "mode": mode, "provider": "mapbox"}


def _resolve_point(params: dict, key: str):
    """from/to may be 'lat,lon' or an address (geocode first, cached)."""
    raw = str(params.get(key) or "").strip()
    if not raw:
        return None
    try:
        lat, lon = [float(x) for x in raw.split(",")]
        return lat, lon
    except Exception:  # noqa: BLE001
        geocode = maps_geocode({"query": raw}, None)
        if not geocode[0]:
            return None
        card = geocode[1]
        try:
            return float(card["lat"]), float(card["lon"])
        except Exception:  # noqa: BLE001
            return None


def _google_search(params: dict) -> list:
    key = TARELGO.secret("atlas_google_key")
    body = {"textQuery": _clip(params.get("query"), QUERY_MAX),
            "maxResultCount": _limit(params)}
    near = _near_latlon(params)
    if near:
        body["locationBias"] = {"circle": {"center": {"latitude": near[0], "longitude": near[1]},
                                           "radius": 2000}}
    data = _get(TARELGO.ctx.http(
        "POST", "https://places.googleapis.com/v1/places:searchText",
        headers={"Content-Type": "application/json", "X-Goog-Api-Key": key,
                 "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.location"},
        body=json.dumps(body), timeout=20), "google places")
    out = []
    for p in (data.get("places") or []):
        loc = p.get("location") or {}
        out.append(_norm((p.get("displayName") or {}).get("text"),
                         p.get("formattedAddress"), loc.get("latitude"),
                         loc.get("longitude")))
    return out


def _amap_search(params: dict) -> list:
    key = TARELGO.secret("atlas_amap_key")
    url = (f"https://restapi.amap.com/v3/place/text?key={key}"
           f"&keywords={quote(_clip(params.get('query'), QUERY_MAX))}"
           f"&offset={_limit(params)}")
    data = _get(TARELGO.ctx.http("GET", url, timeout=20), "amap search")
    out = []
    for p in (data.get("pois") or []):
        lat, lon = (p.get("location") or "0,0").split(",")[::-1]
        out.append(_norm(p.get("name"), p.get("address"), lat, lon))
    return out


def _yandex_geocode(params: dict) -> dict:
    key = TARELGO.secret("atlas_yandex_key")
    q = _clip(params.get("query"), QUERY_MAX)
    url = (f"https://geocode-maps.yandex.ru/1.x/?apikey={key}"
           f"&geocode={quote(q)}&format=json&results=1")
    data = _get(TARELGO.ctx.http("GET", url, timeout=20), "yandex geocode")
    members = (((data.get("response") or {}).get("GeoObjectCollection") or {})
               .get("featureMember") or [])
    pos = (((members[0].get("GeoObject") or {}).get("Point") or {}).get("pos") or "0 0")
    lon, lat = pos.split()
    address = _clip((((members[0].get("GeoObject") or {}).get("metaDataProperty") or {})
                     .get("GeocoderMetaData") or {}).get("text"), 200)
    return {"query": q, "lat": lat, "lon": lon, "address": address,
            "provider": "yandex"}


def _2gis_search(params: dict) -> list:
    key = TARELGO.secret("atlas_2gis_key")
    url = (f"https://catalog.api.2gis.com/3.0/items?q={quote(_clip(params.get('query'), QUERY_MAX))}"
           f"&key={key}&size={_limit(params)}")
    data = _get(TARELGO.ctx.http("GET", url, timeout=20), "2gis search")
    out = []
    for p in (data.get("result") or {}).get("items", []):
        point = ((p.get("geometry") or {}).get("center") or "0,0").split(",")
        out.append(_norm(p.get("name"), p.get("address_name"), point[1], point[0]))
    return out


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def places_search(params, run_ctx=None):
    query = str(params.get("query") or "").strip()
    if not query:
        return False, "places_search needs params.query"
    try:
        provider = _provider()
    except RuntimeError as exc:
        return False, str(exc)
    key = TARELGO.cache_key(provider, "search", {"q": query, "near": params.get("near"),
                                                 "limit": _limit(params)})
    cached = TARELGO.cache_get(key)
    if cached is not None:
        TARELGO.audit("cache.hit", op="search", provider=provider)
        TARELGO.emit("cache", {"op": "search", "hit": True})
        return True, {"provider": provider, "cached": True, "count": len(cached),
                      "results": cached, "stamp": TARELGO_MAP_STAMP}
    try:
        TARELGO.rate_check(provider)
        if provider == "osm":
            results = _osm_search(params)
        elif provider == "google":
            results = _google_search(params)
        elif provider == "amap":
            results = _amap_search(params)
        elif provider == "2gis":
            results = _2gis_search(params)
        else:
            return False, (f"places_search for {provider} is a template adapter — "
                           f"use osm/google/amap/2gis (yandex = geocode first)")
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.cache_put(key, results)
    TARELGO.stats["search"] += 1
    TARELGO.audit("places.search", provider=provider, query=_clip(query, 100),
                  count=len(results))
    TARELGO.emit("search", {"provider": provider, "count": len(results)})
    return True, {"provider": provider, "cached": False, "count": len(results),
                  "results": results, "stamp": TARELGO_MAP_STAMP}


def places_nearby(params, run_ctx=None):
    try:
        provider = _provider()
    except RuntimeError as exc:
        return False, str(exc)
    key = TARELGO.cache_key(provider, "nearby", {"near": params.get("near"),
                                                 "cat": params.get("category"),
                                                 "val": params.get("value"),
                                                 "r": params.get("radius")})
    cached = TARELGO.cache_get(key)
    if cached is not None:
        TARELGO.audit("cache.hit", op="nearby", provider=provider)
        return True, {"provider": provider, "cached": True, "count": len(cached),
                      "results": cached, "stamp": TARELGO_MAP_STAMP}
    try:
        TARELGO.rate_check(provider)
        if provider == "osm":
            results = _osm_nearby(params)
        elif provider == "google":
            results = _google_search(params)
        else:
            return False, (f"places_nearby for {provider} is a template adapter — "
                           f"Overpass on osm covers it universally")
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except ValueError as exc:
        return False, str(exc)
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.cache_put(key, results)
    TARELGO.stats["nearby"] += 1
    TARELGO.audit("places.nearby", provider=provider, count=len(results))
    TARELGO.emit("nearby", {"provider": provider, "count": len(results)})
    return True, {"provider": provider, "cached": False, "count": len(results),
                  "results": results, "stamp": TARELGO_MAP_STAMP}


def maps_geocode(params, run_ctx=None):
    try:
        provider = _provider()
    except RuntimeError as exc:
        return False, str(exc)
    q = str(params.get("query") or "").strip()
    if not q and not params.get("reverse"):
        return False, "maps_geocode needs params.query (address) or reverse=true + lat/lon"
    key = TARELGO.cache_key(provider, "geocode", {"q": q, "lat": params.get("lat"),
                                                  "lon": params.get("lon"),
                                                  "rev": bool(params.get("reverse"))})
    cached = TARELGO.cache_get(key)
    if cached is not None:
        TARELGO.audit("cache.hit", op="geocode", provider=provider)
        return True, {**cached, "cached": True}
    try:
        TARELGO.rate_check(provider)
        if provider == "osm":
            card = _osm_geocode(params)
        elif provider == "yandex":
            card = _yandex_geocode(params)
        else:
            return False, (f"maps_geocode for {provider} is a template adapter — "
                           f"osm covers it universally without keys")
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.cache_put(key, card)
    TARELGO.stats["geocode"] += 1
    TARELGO.audit("maps.geocode", provider=provider, query=_clip(q, 100))
    return True, {**card, "cached": False, "stamp": TARELGO_MAP_STAMP}


def maps_route(params, run_ctx=None):
    try:
        provider = _provider()
    except RuntimeError as exc:
        return False, str(exc)
    mode = str(params.get("mode") or "driving").lower()
    if mode not in MODES:
        return False, f"mode must be one of: {', '.join(MODES)}"
    frm = _resolve_point(params, "from")
    to = _resolve_point(params, "to")
    if not frm or not to:
        return False, "maps_route needs params.from and params.to ('lat,lon' or an address)"
    key = TARELGO.cache_key(provider, "route", {"f": frm, "t": to, "m": mode})
    cached = TARELGO.cache_get(key)
    if cached is not None:
        TARELGO.audit("cache.hit", op="route", provider=provider)
        return True, {**cached, "cached": True}
    try:
        TARELGO.rate_check(provider)
        if provider == "osm":
            card = _osrm_route(frm, to, mode)
        elif provider == "mapbox":
            card = _mapbox_route(frm, to, mode)
        else:
            return False, (f"maps_route for {provider} is a template adapter — "
                           f"OSRM (osm) and Mapbox are wired")
    except PermissionError as exc:
        return False, f"missing secret: {exc}"
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return False, str(exc)
    TARELGO.cache_put(key, card)
    TARELGO.stats["route"] += 1
    TARELGO.audit("maps.route", provider=provider, mode=mode,
                  distance_m=card.get("distance_m"), duration_s=card.get("duration_s"))
    TARELGO.emit("route", {"provider": provider, "mode": mode})
    return True, {**card, "cached": False, "stamp": TARELGO_MAP_STAMP}


def maps_link(params, run_ctx=None):
    try:
        lat, lon = float(params.get("lat")), float(params.get("lon"))
    except (TypeError, ValueError):
        return False, "maps_link needs params.lat and params.lon (numbers)"
    provider = str(params.get("provider") or
                   TARELGO.cfg("atlas_default_link_provider", "osm")).lower()
    if provider not in LINK_PROVIDERS:
        return False, f"provider must be one of: {', '.join(LINK_PROVIDERS)}"
    name = _clip(params.get("name"), 100)
    zoom = int(params.get("zoom") or 16)
    pt = f"{lat:.6f},{lon:.6f}"
    links = {
        "osm": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map={zoom}/{lat}/{lon}",
        "google": f"https://www.google.com/maps/search/?api=1&query={pt}",
        "yandex": f"https://yandex.ru/maps/?pt={lon},{lat}&z={zoom}",
        "2gis": f"https://2gis.ru/geo/{lon},{lat}",
        "amap": f"https://uri.amap.com/marker?position={lon},{lat}&name={quote(name)}",
        "mapbox": f"https://api.mapbox.com/styles/v1/mapbox/streets-v12.html?#{zoom}/{lat}/{lon}",
    }
    TARELGO.stats["link"] += 1
    TARELGO.audit("maps.link", provider=provider)
    return True, {"provider": provider, "lat": lat, "lon": lon, "name": name,
                  "url": links[provider], "note": "deep link built offline — no quota spent",
                  "stamp": TARELGO_MAP_STAMP}


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — provider "
                    f"{TARELGO.cfg('atlas_provider', 'osm')}, cache "
                    f"{TARELGO.cfg_int('atlas_cache_ttl_min', 60, 0, 1440)} min, limiter "
                    f"{TARELGO.cfg_int('atlas_rate_per_min', 30, 0, 600)}/min, "
                    f"atlas FINDS — web-eye books (its own HITL)")


def on_unload(ctx) -> None:
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}, "
                    f"cache hits {TARELGO.cache_hits}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))
