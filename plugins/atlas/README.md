# atlas — maps and local search for TarelGo AIA

**Version:** 1.0.2 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
**atlas — the cartographer of the pride**: searches places by category and
geolocation, geocodes addresses, builds routes and hands deep links to the
chat. Every result is normalized to one shape `{name, address, lat, lon,
url?}` — whichever provider sits under the config key. Cache and limiter are
built into the code: a curious Trail will not burn the map quota.

| Action | What it does |
| --- | --- |
| `places_search` | text search of places (query + optional `near=lat,lon`) — a normalized list |
| `places_nearby` | category around a point (`amenity/shop/leisure` + radius) — Overpass on osm, native adapters where available |
| `maps_geocode` | address → `{lat, lon}` (and reverse: `reverse=true` + lat/lon) |
| `maps_route` | route from → to (driving/walking/bike) with distance/duration |
| `maps_link` | deep link to a place — **pure stdlib, no network and no quota**: osm/google/yandex/2gis/amap/mapbox |

## Providers (one config key, the kernel untouched)

| Provider | `atlas_provider` | Secrets | Coverage |
| --- | --- | --- | --- |
| OpenStreetMap (default) | `osm` | — no keys | search (Nominatim) + nearby (Overpass) + route (OSRM) + geocoding |
| Google Places | `google` | `atlas_google_key` | search (+ nearby via the same API) |
| Mapbox | `mapbox` | `atlas_mapbox_token` | route (Directions) |
| Yandex Maps (Russia) | `yandex` | `atlas_yandex_key` | geocoding |
| 2GIS (Russia) | `2gis` | `atlas_2gis_key` | search |
| Amap/Gaode (China) | `amap` | `atlas_amap_key` | search |

OSM covers everything without a single key — that is why it is the default;
local providers are added with one adapter, the kernel stays untouched.

## Security and safeguards

- **Cache**: `(provider, op, params)` → `data/plugins/atlas/cache.json`,
  TTL `atlas_cache_ttl_min` (60 min, 0 = off); fresh entries evict old ones,
  cap 500. A cache hit is honestly marked (`cached: true`) and audited.
- **Limiter**: a 60 s sliding window per provider (`atlas_rate_per_min`,
  30/min) — exceeding it is a clean error with a hint, not a silent
  zeroing of the quota.
- **atlas FINDS — web-eye books**: ordering/booking goes through web-eye
  with its HITL gate; atlas never clicks "book".
- OSM policy: an identifying User-Agent (`atlas_user_agent`).
- Audit in `data/plugins/atlas/audit.jsonl`, events on the event bus
  `custom.tarelgo.atlas.*` (search/nearby/route/cache).

## Installation

1. Copy the folder into `plugins/` of the main repo → **Rescan** → **Enable**.
2. The default osm works right away, no keys needed. For the other providers
   put a key into secrets and switch `atlas_provider`.
3. No bridge needed — all traffic goes through ctx.http.

## Example Trail

See `examples/trail.atlas.json`:

```
places_nearby (ice rinks) → maps_route (walking) → maps_link (yandex) → notify_send
```

## Tests

`python -m pytest tests/ -q` — 22 tests, fully offline: cache (a hit without
a repeated HTTP call, TTL, eviction), limiter (refusal and the sliding
window), all providers (osm/nominatim+overpass+osrm, google, mapbox, amap,
yandex, 2gis), deep links without network, clean errors on missing keys.

## Status

- v1.0.0, Plugin API 2.x, `on_failure: fail-closed`, `default_on: false`.
- On the roadmap: native nearby for yandex/2gis/amap (search only now),
  transit route modes, and chaining "atlas found it → web-eye opened the
  booking" into one Trail template.
