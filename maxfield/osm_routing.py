#! /usr/bin/env python
# -*- coding: utf-8 -*-
"""
Ingress Maxfield - osm_routing.py

OpenStreetMap (OSRM via routing.openstreetmap.de) walking and driving routing
with a persistent local SQLite cache so coordinate pairs and route geometries
are only looked up once.
"""

import json
import math
import os
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from io import BytesIO

import numpy as np

_OSRM_PROFILES = {
    'walk': ('https://routing.openstreetmap.de/routed-foot', 'foot'),
    'drive': ('https://routing.openstreetmap.de/routed-car', 'driving'),
}

_USER_AGENT = 'ingress-maxfield/4.0 (OSM routing with local cache)'
_HTTP_TIMEOUT = 20
_MAX_TABLE_COORDS = 50
_UNREACHABLE_PENALTY_FACTOR = 3.0
_DEFAULT_SPEED_MPS = {
    'walk': 1.2,
    'drive': 8.0,
}

_OSM_TILE_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
_OSM_TILE_PROVIDER = 'osm_standard'
_OSM_TILE_MAX_ZOOM = 19
_OSM_TILE_MAX_CROP_PX = 768.0


def latlon_to_world_px(lat_deg, lon_deg, zoom):
    """
    Convert (lat_deg, lon_deg) at integer/float zoom to Web Mercator world
    pixel coordinates (top-left origin, +x East, +y South).
    """
    n = 256.0 * (2.0 ** float(zoom))
    x = (float(lon_deg) + 180.0) / 360.0 * n
    lat_rad = math.radians(max(-85.05112878, min(85.05112878, float(lat_deg))))
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
    return x, y


def default_cache_path():
    """
    Return the default persistent SQLite cache path.
    Prefers <repo_root>/.maxfield_cache/osm_cache.sqlite if writable,
    otherwise falls back to ~/.maxfield/osm_cache.sqlite.
    """
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidate_dir = os.path.join(repo_root, '.maxfield_cache')
    try:
        os.makedirs(candidate_dir, exist_ok=True)
        if os.access(candidate_dir, os.W_OK):
            return os.path.join(candidate_dir, 'osm_cache.sqlite')
    except OSError:
        pass
    home_dir = os.path.join(os.path.expanduser('~'), '.maxfield')
    os.makedirs(home_dir, exist_ok=True)
    return os.path.join(home_dir, 'osm_cache.sqlite')


def _coord_key(lat, lon):
    """Normalize (lat, lon) to stable 6-decimal string keys."""
    return ("{0:.6f}".format(float(lat)), "{0:.6f}".format(float(lon)))


def _now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class OSMRoutingCache:
    """Persistent SQLite cache for OSRM pair matrices, point snaps, and leg polylines."""

    def __init__(self, cache_path=None):
        self.cache_path = cache_path or default_cache_path()
        parent = os.path.dirname(os.path.abspath(self.cache_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_db()

    def _connect(self):
        return sqlite3.connect(self.cache_path)

    def _init_db(self):
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pair_costs (
                        profile TEXT NOT NULL,
                        from_lat TEXT NOT NULL,
                        from_lon TEXT NOT NULL,
                        to_lat TEXT NOT NULL,
                        to_lon TEXT NOT NULL,
                        distance_m REAL,
                        duration_s REAL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (profile, from_lat, from_lon, to_lat, to_lon)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS point_snaps (
                        profile TEXT NOT NULL,
                        lat TEXT NOT NULL,
                        lon TEXT NOT NULL,
                        snap_distance_m REAL,
                        snapped_lat REAL,
                        snapped_lon REAL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (profile, lat, lon)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS route_geometries (
                        profile TEXT NOT NULL,
                        from_lat TEXT NOT NULL,
                        from_lon TEXT NOT NULL,
                        to_lat TEXT NOT NULL,
                        to_lon TEXT NOT NULL,
                        distance_m REAL,
                        duration_s REAL,
                        coords_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (profile, from_lat, from_lon, to_lat, to_lon)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS map_tiles (
                        provider TEXT NOT NULL,
                        z INTEGER NOT NULL,
                        x INTEGER NOT NULL,
                        y INTEGER NOT NULL,
                        png_blob BLOB NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (provider, z, x, y)
                    )
                    """
                )
        finally:
            conn.close()

    def get_pair_costs(self, profile, coords):
        """
        Return cached {(i, j): (distance_m, duration_s)} for coords = [(lat, lon), ...].
        distance_m / duration_s may be None if the pair was cached as unreachable.
        """
        n = len(coords)
        if n < 2:
            return {}
        keys = [_coord_key(lat, lon) for lat, lon in coords]
        key_to_indices = {}
        for idx, k in enumerate(keys):
            key_to_indices.setdefault(k, []).append(idx)

        unique_lats = sorted({k[0] for k in keys})
        unique_lons = sorted({k[1] for k in keys})
        lat_ph = ','.join('?' for _ in unique_lats)
        lon_ph = ','.join('?' for _ in unique_lons)
        sql = (
            "SELECT from_lat, from_lon, to_lat, to_lon, distance_m, duration_s "
            "FROM pair_costs WHERE profile = ? "
            "AND from_lat IN ({0}) AND from_lon IN ({1}) "
            "AND to_lat IN ({0}) AND to_lon IN ({1})"
        ).format(lat_ph, lon_ph)
        params = [profile] + unique_lats + unique_lons + unique_lats + unique_lons

        cached = {}
        conn = self._connect()
        try:
            cur = conn.execute(sql, params)
            for f_lat, f_lon, t_lat, t_lon, dist_m, dur_s in cur.fetchall():
                src_list = key_to_indices.get((f_lat, f_lon), [])
                dst_list = key_to_indices.get((t_lat, t_lon), [])
                for i in src_list:
                    for j in dst_list:
                        if i != j:
                            cached[(i, j)] = (dist_m, dur_s)
        finally:
            conn.close()
        return cached

    def put_pair_costs(self, profile, rows):
        """
        Persist iterable of (from_lat, from_lon, to_lat, to_lon, distance_m, duration_s).
        """
        now = _now_iso()
        payload = []
        for f_lat, f_lon, t_lat, t_lon, dist_m, dur_s in rows:
            fk = _coord_key(f_lat, f_lon)
            tk = _coord_key(t_lat, t_lon)
            payload.append((profile, fk[0], fk[1], tk[0], tk[1], dist_m, dur_s, now))
        if not payload:
            return
        conn = self._connect()
        try:
            with conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO pair_costs
                    (profile, from_lat, from_lon, to_lat, to_lon, distance_m, duration_s, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload,
                )
        finally:
            conn.close()

    def get_point_snaps(self, profile, coords):
        """Return cached {i: snap_distance_m} for coords = [(lat, lon), ...]."""
        if not coords:
            return {}
        keys = [_coord_key(lat, lon) for lat, lon in coords]
        key_to_indices = {}
        for idx, k in enumerate(keys):
            key_to_indices.setdefault(k, []).append(idx)

        unique_lats = sorted({k[0] for k in keys})
        unique_lons = sorted({k[1] for k in keys})
        lat_ph = ','.join('?' for _ in unique_lats)
        lon_ph = ','.join('?' for _ in unique_lons)
        sql = (
            "SELECT lat, lon, snap_distance_m FROM point_snaps "
            "WHERE profile = ? AND lat IN ({0}) AND lon IN ({1})"
        ).format(lat_ph, lon_ph)
        params = [profile] + unique_lats + unique_lons

        snaps = {}
        conn = self._connect()
        try:
            cur = conn.execute(sql, params)
            for lat_s, lon_s, snap_d in cur.fetchall():
                for idx in key_to_indices.get((lat_s, lon_s), []):
                    snaps[idx] = snap_d
        finally:
            conn.close()
        return snaps

    def put_point_snaps(self, profile, rows):
        """
        Persist iterable of (lat, lon, snap_distance_m, snapped_lat, snapped_lon).
        """
        now = _now_iso()
        payload = []
        for lat, lon, snap_d, s_lat, s_lon in rows:
            k = _coord_key(lat, lon)
            payload.append((profile, k[0], k[1], snap_d, s_lat, s_lon, now))
        if not payload:
            return
        conn = self._connect()
        try:
            with conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO point_snaps
                    (profile, lat, lon, snap_distance_m, snapped_lat, snapped_lon, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload,
                )
        finally:
            conn.close()

    def get_route_geometry(self, profile, from_coord, to_coord):
        """Return cached {'distance_m', 'duration_s', 'coords': [[lat, lon], ...]} or None."""
        fk = _coord_key(from_coord[0], from_coord[1])
        tk = _coord_key(to_coord[0], to_coord[1])
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                SELECT distance_m, duration_s, coords_json
                FROM route_geometries
                WHERE profile = ? AND from_lat = ? AND from_lon = ?
                  AND to_lat = ? AND to_lon = ?
                """,
                (profile, fk[0], fk[1], tk[0], tk[1]),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                'distance_m': row[0],
                'duration_s': row[1],
                'coords': json.loads(row[2]),
            }
        finally:
            conn.close()

    def put_route_geometry(self, profile, from_coord, to_coord, dist_m, dur_s, coords):
        """Persist route polyline [[lat, lon], ...] between two coordinates."""
        fk = _coord_key(from_coord[0], from_coord[1])
        tk = _coord_key(to_coord[0], to_coord[1])
        now = _now_iso()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO route_geometries
                    (profile, from_lat, from_lon, to_lat, to_lon,
                     distance_m, duration_s, coords_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        profile,
                        fk[0],
                        fk[1],
                        tk[0],
                        tk[1],
                        dist_m,
                        dur_s,
                        json.dumps(coords),
                        now,
                    ),
                )
        finally:
            conn.close()

    def get_tile(self, provider, z, x, y):
        """Return cached PNG bytes for a map tile (provider, z, x, y), or None."""
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                SELECT png_blob FROM map_tiles
                WHERE provider = ? AND z = ? AND x = ? AND y = ?
                """,
                (provider, int(z), int(x), int(y)),
            )
            row = cur.fetchone()
            return bytes(row[0]) if row is not None else None
        finally:
            conn.close()

    def put_tile(self, provider, z, x, y, png_bytes):
        """Persist raw PNG bytes for a map tile."""
        now = _now_iso()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO map_tiles
                    (provider, z, x, y, png_blob, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (provider, int(z), int(x), int(y), bytes(png_bytes), now),
                )
        finally:
            conn.close()


def _fetch_json(url):
    """Fetch JSON from OSRM with polite User-Agent and single retry on 429/5xx."""
    last_err = None
    for attempt in range(2):
        req = urllib.request.Request(url, headers={'User-Agent': _USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
                raw = resp.read().decode('utf-8')
                data = json.loads(raw)
                if data.get('code') != 'Ok':
                    raise RuntimeError(
                        "OSRM returned error code={0} message={1}".format(
                            data.get('code'), data.get('message', '')
                        )
                    )
                return data
        except urllib.error.HTTPError as err:
            last_err = err
            if attempt == 0 and (err.code == 429 or err.code >= 500):
                time.sleep(1.5)
                continue
            raise
        except Exception as err:
            last_err = err
            raise
    raise last_err


def _fetch_table_block(base_url, profile_name, coords, src_indices, dst_indices):
    """
    Query OSRM /table/v1 for the given src_indices -> dst_indices subset of coords.
    Note: OSRM expects lon,lat ordering in URLs.
    """
    unique_indices = sorted(set(src_indices) | set(dst_indices))
    pos_in_req = {orig_idx: req_pos for req_pos, orig_idx in enumerate(unique_indices)}
    coord_str = ';'.join(
        "{0:.6f},{1:.6f}".format(coords[idx][1], coords[idx][0])
        for idx in unique_indices
    )
    if (
        len(unique_indices) == len(coords)
        and len(src_indices) == len(coords)
        and len(dst_indices) == len(coords)
    ):
        url = "{0}/table/v1/{1}/{2}?annotations=duration,distance".format(
            base_url, profile_name, coord_str
        )
    else:
        src_str = ';'.join(str(pos_in_req[i]) for i in src_indices)
        dst_str = ';'.join(str(pos_in_req[j]) for j in dst_indices)
        url = (
            "{0}/table/v1/{1}/{2}?annotations=duration,distance"
            "&sources={3}&destinations={4}"
        ).format(base_url, profile_name, coord_str, src_str, dst_str)

    data = _fetch_json(url)
    distances = data['distances']
    durations = data['durations']
    sources_meta = data.get('sources', [])
    destinations_meta = data.get('destinations', [])

    pair_rows = []
    snap_rows = []

    for r_idx, orig_i in enumerate(src_indices):
        if r_idx < len(sources_meta) and sources_meta[r_idx]:
            loc = sources_meta[r_idx].get('location') or [None, None]
            snap_rows.append(
                (
                    coords[orig_i][0],
                    coords[orig_i][1],
                    sources_meta[r_idx].get('distance'),
                    loc[1],
                    loc[0],
                )
            )
        for c_idx, orig_j in enumerate(dst_indices):
            if orig_i == orig_j:
                continue
            d_m = distances[r_idx][c_idx]
            t_s = durations[r_idx][c_idx]
            pair_rows.append(
                (
                    coords[orig_i][0],
                    coords[orig_i][1],
                    coords[orig_j][0],
                    coords[orig_j][1],
                    None if d_m is None else float(d_m),
                    None if t_s is None else float(t_s),
                )
            )

    for c_idx, orig_j in enumerate(dst_indices):
        if c_idx < len(destinations_meta) and destinations_meta[c_idx]:
            loc = destinations_meta[c_idx].get('location') or [None, None]
            snap_rows.append(
                (
                    coords[orig_j][0],
                    coords[orig_j][1],
                    destinations_meta[c_idx].get('distance'),
                    loc[1],
                    loc[0],
                )
            )

    return pair_rows, snap_rows


def get_osm_travel_matrices(
    portals, straight_dists, travel_mode='walk', cache_file=None, verbose=False
):
    """
    Build N x N integer travel distance (meters) and travel time (seconds)
    matrices using OpenStreetMap OSRM with persistent SQLite caching.

    Falls back cleanly to straight-line distances on network/HTTP failure.
    """
    if travel_mode not in _OSRM_PROFILES:
        raise ValueError(
            "Unsupported travel_mode '{0}'. Expected one of {1}.".format(
                travel_mode, sorted(_OSRM_PROFILES.keys())
            )
        )

    n = len(portals)
    coords = [(float(p['lat']), float(p['lon'])) for p in portals]
    if n < 2:
        return {
            'used_osm': True,
            'travel_dists': np.zeros((n, n), dtype=int),
            'travel_times': np.zeros((n, n), dtype=int),
            'snap_dists': [0.0] * n,
            'unreachable_pairs': set(),
            'cache_hits': 0,
            'cache_misses': 0,
            'api_requests': 0,
            'cache_file': cache_file or default_cache_path(),
        }

    base_url, profile_name = _OSRM_PROFILES[travel_mode]
    cache = OSMRoutingCache(cache_file)

    cached_pairs = cache.get_pair_costs(travel_mode, coords)
    cached_snaps = cache.get_point_snaps(travel_mode, coords)

    total_off_diag = n * (n - 1)
    missing_pairs = [
        (i, j)
        for i in range(n)
        for j in range(n)
        if i != j and (i, j) not in cached_pairs
    ]
    missing_snaps = [i for i in range(n) if i not in cached_snaps]

    cache_hits = len(cached_pairs)
    cache_misses = len(missing_pairs)
    api_requests = 0

    if missing_pairs or missing_snaps:
        if verbose:
            print(
                "Querying OpenStreetMap ({0}) routing for {1} uncached pair(s) "
                "({2}/{3} cached)...".format(
                    travel_mode, len(missing_pairs), cache_hits, total_off_diag
                )
            )
        try:
            if n <= _MAX_TABLE_COORDS and (len(missing_pairs) >= total_off_diag // 2 or not cached_pairs):
                all_idx = list(range(n))
                pair_rows, snap_rows = _fetch_table_block(
                    base_url, profile_name, coords, all_idx, all_idx
                )
                api_requests += 1
                cache.put_pair_costs(travel_mode, pair_rows)
                cache.put_point_snaps(travel_mode, snap_rows)
            else:
                block_size = max(1, _MAX_TABLE_COORDS // 2)
                blocks = [
                    list(range(start, min(start + block_size, n)))
                    for start in range(0, n, block_size)
                ]
                missing_pair_set = set(missing_pairs)
                missing_snap_set = set(missing_snaps)
                for b_src in blocks:
                    for b_dst in blocks:
                        need_block = any(
                            (i, j) in missing_pair_set
                            for i in b_src
                            for j in b_dst
                            if i != j
                        ) or any(i in missing_snap_set for i in b_src) or any(
                            j in missing_snap_set for j in b_dst
                        )
                        if not need_block:
                            continue
                        pair_rows, snap_rows = _fetch_table_block(
                            base_url, profile_name, coords, b_src, b_dst
                        )
                        api_requests += 1
                        cache.put_pair_costs(travel_mode, pair_rows)
                        cache.put_point_snaps(travel_mode, snap_rows)
                        for i in b_src:
                            missing_snap_set.discard(i)
                        for j in b_dst:
                            missing_snap_set.discard(j)

            cached_pairs = cache.get_pair_costs(travel_mode, coords)
            cached_snaps = cache.get_point_snaps(travel_mode, coords)
        except Exception as err:
            print(
                "Warning: OpenStreetMap routing failed ({0}). "
                "Falling back to straight-line distances.".format(err)
            )
            return {
                'used_osm': False,
                'travel_dists': np.array(straight_dists, dtype=int),
                'travel_times': np.array(straight_dists, dtype=int),
                'snap_dists': [None] * n,
                'unreachable_pairs': set(),
                'cache_hits': cache_hits,
                'cache_misses': cache_misses,
                'api_requests': api_requests,
                'cache_file': cache.cache_path,
            }
    elif verbose:
        print(
            "OpenStreetMap ({0}) routing: 100% cache hit ({1}/{2} pairs, "
            "0 API requests) from {3}".format(
                travel_mode, cache_hits, total_off_diag, cache.cache_path
            )
        )

    travel_dists = np.zeros((n, n), dtype=int)
    travel_times = np.zeros((n, n), dtype=int)
    unreachable_pairs = set()

    default_speed = _DEFAULT_SPEED_MPS[travel_mode]
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            d_m, t_s = cached_pairs.get((i, j), (None, None))
            if d_m is None or t_s is None:
                unreachable_pairs.add((i, j))
                fallback_d = int(
                    round(max(float(straight_dists[i, j]) * _UNREACHABLE_PENALTY_FACTOR, 1.0))
                )
                fallback_t = int(round(max(fallback_d / default_speed, 1.0)))
                travel_dists[i, j] = fallback_d
                travel_times[i, j] = fallback_t
            else:
                travel_dists[i, j] = int(round(float(d_m)))
                travel_times[i, j] = int(round(float(t_s)))

    snap_dists = [
        None if cached_snaps.get(i) is None else float(cached_snaps[i])
        for i in range(n)
    ]

    if verbose and api_requests > 0:
        print(
            "OpenStreetMap ({0}) routing complete: {1} API request(s), "
            "cache updated at {2}".format(
                travel_mode, api_requests, cache.cache_path
            )
        )

    return {
        'used_osm': True,
        'travel_dists': travel_dists,
        'travel_times': travel_times,
        'snap_dists': snap_dists,
        'unreachable_pairs': unreachable_pairs,
        'cache_hits': cache_hits,
        'cache_misses': cache_misses,
        'api_requests': api_requests,
        'cache_file': cache.cache_path,
    }


def get_osm_leg_geometries(
    portals, leg_pairs, travel_mode='walk', cache_file=None, verbose=False
):
    """
    Fetch or retrieve from cache the route polylines [[lat, lon], ...] for
    each unique (origin_idx, dest_idx) leg in the solved route.
    """
    if travel_mode not in _OSRM_PROFILES:
        raise ValueError(
            "Unsupported travel_mode '{0}'.".format(travel_mode)
        )

    unique_legs = []
    seen = set()
    for u, v in leg_pairs:
        if u is None or v is None or u == v:
            continue
        pair = (int(u), int(v))
        if pair not in seen:
            seen.add(pair)
            unique_legs.append(pair)

    if not unique_legs:
        return {
            'geometries': {},
            'cache_hits': 0,
            'cache_misses': 0,
            'api_requests': 0,
        }

    base_url, profile_name = _OSRM_PROFILES[travel_mode]
    cache = OSMRoutingCache(cache_file)
    geometries = {}
    cache_hits = 0
    cache_misses = 0
    api_requests = 0

    for u, v in unique_legs:
        c_from = (float(portals[u]['lat']), float(portals[u]['lon']))
        c_to = (float(portals[v]['lat']), float(portals[v]['lon']))
        cached = cache.get_route_geometry(travel_mode, c_from, c_to)
        if cached is not None:
            geometries[(u, v)] = cached['coords']
            cache_hits += 1
            continue

        cache_misses += 1
        url = (
            "{0}/route/v1/{1}/{2:.6f},{3:.6f};{4:.6f},{5:.6f}"
            "?overview=full&geometries=geojson"
        ).format(base_url, profile_name, c_from[1], c_from[0], c_to[1], c_to[0])
        try:
            data = _fetch_json(url)
            api_requests += 1
            routes = data.get('routes') or []
            if routes:
                r0 = routes[0]
                raw_coords = r0.get('geometry', {}).get('coordinates', [])
                lat_lon_coords = [
                    [float(pt[1]), float(pt[0])] for pt in raw_coords if len(pt) >= 2
                ]
                if lat_lon_coords:
                    cache.put_route_geometry(
                        travel_mode,
                        c_from,
                        c_to,
                        r0.get('distance'),
                        r0.get('duration'),
                        lat_lon_coords,
                    )
                    geometries[(u, v)] = lat_lon_coords
        except Exception as err:
            if verbose:
                print(
                    "Warning: could not fetch route geometry for #{0} -> #{1} ({2}).".format(
                        u, v, err
                    )
                )

    if verbose:
        print(
            "Route leg geometries ({0}): {1} cache hit(s), {2} fetched "
            "({3} API request(s)).".format(
                travel_mode, cache_hits, len(geometries) - cache_hits, api_requests
            )
        )

    return {
        'geometries': geometries,
        'cache_hits': cache_hits,
        'cache_misses': cache_misses,
        'api_requests': api_requests,
    }


def _fetch_tile_bytes(url):
    """Fetch raw PNG tile bytes with descriptive User-Agent and single retry."""
    last_err = None
    for attempt in range(2):
        req = urllib.request.Request(url, headers={'User-Agent': _USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            last_err = err
            if attempt == 0 and (err.code == 429 or err.code >= 500):
                time.sleep(1.5)
                continue
            raise
        except Exception as err:
            last_err = err
            raise
    raise last_err


def build_osm_map_background(
    portals, route_geometries=None, cache_file=None, verbose=False,
    svg_size=640, pad=58
):
    """
    Fetch (with persistent SQLite caching) and stitch OpenStreetMap standard
    tiles into a crisp (svg_size x svg_size) PNG aligned to the portal and
    route bounding box.

    Returns a dict with 'png_bytes', 'zoom', 'x_min_w', 'y_min_w', 'crop_px',
    'svg_size', 'attribution', and cache stats, or None if unavailable.
    """
    points = [(float(p['lat']), float(p['lon'])) for p in portals]
    if route_geometries:
        for leg_pts in route_geometries.values():
            for pt in leg_pts:
                if len(pt) >= 2:
                    points.append((float(pt[0]), float(pt[1])))
    if not points:
        return None

    try:
        from PIL import Image
    except ImportError:
        if verbose:
            print("Warning: Pillow is not installed; skipping OSM map background.")
        return None

    usable_ratio = (float(svg_size) - 2.0 * float(pad)) / float(svg_size)
    chosen = None
    for zoom in range(_OSM_TILE_MAX_ZOOM, 0, -1):
        world_pts = [latlon_to_world_px(lat, lon, zoom) for lat, lon in points]
        wxs = [pt[0] for pt in world_pts]
        wys = [pt[1] for pt in world_pts]
        span = max(max(wxs) - min(wxs), max(wys) - min(wys), 1.0)
        crop_px = span / usable_ratio
        chosen = (zoom, wxs, wys, crop_px)
        if crop_px <= _OSM_TILE_MAX_CROP_PX:
            break

    zoom, wxs, wys, crop_px = chosen
    cx = (min(wxs) + max(wxs)) / 2.0
    cy = (min(wys) + max(wys)) / 2.0
    x_min_w = cx - crop_px / 2.0
    y_min_w = cy - crop_px / 2.0

    n_tiles = 1 << zoom
    tx_min = int(math.floor(x_min_w / 256.0))
    tx_max = int(math.floor((x_min_w + crop_px - 1e-9) / 256.0))
    ty_min = max(0, int(math.floor(y_min_w / 256.0)))
    ty_max = min(n_tiles - 1, int(math.floor((y_min_w + crop_px - 1e-9) / 256.0)))

    canvas_w = (tx_max - tx_min + 1) * 256
    canvas_h = (ty_max - ty_min + 1) * 256
    canvas = Image.new('RGB', (canvas_w, canvas_h))

    cache = OSMRoutingCache(cache_file)
    cache_hits = 0
    cache_misses = 0
    api_requests = 0

    for tx in range(tx_min, tx_max + 1):
        wrapped_x = tx % n_tiles
        for ty in range(ty_min, ty_max + 1):
            png_blob = cache.get_tile(_OSM_TILE_PROVIDER, zoom, wrapped_x, ty)
            if png_blob is not None:
                cache_hits += 1
            else:
                cache_misses += 1
                url = _OSM_TILE_URL.format(z=zoom, x=wrapped_x, y=ty)
                try:
                    png_blob = _fetch_tile_bytes(url)
                    api_requests += 1
                    cache.put_tile(_OSM_TILE_PROVIDER, zoom, wrapped_x, ty, png_blob)
                except Exception as err:
                    if verbose:
                        print(
                            "Warning: could not fetch OSM map tile z={0} ({1}). "
                            "Falling back to vector grid.".format(zoom, err)
                        )
                    return None
            with Image.open(BytesIO(png_blob)) as tile_img:
                tile_rgb = tile_img.convert('RGB')
                canvas.paste(tile_rgb, ((tx - tx_min) * 256, (ty - ty_min) * 256))

    left = x_min_w - tx_min * 256.0
    top = y_min_w - ty_min * 256.0
    cropped = canvas.transform(
        (int(svg_size), int(svg_size)),
        Image.Transform.EXTENT,
        (left, top, left + crop_px, top + crop_px),
        resample=Image.Resampling.BICUBIC,
    )
    quantized = cropped.convert('P', palette=Image.Palette.ADAPTIVE, colors=256)
    buf = BytesIO()
    quantized.save(buf, format='PNG', optimize=True)
    png_bytes = buf.getvalue()

    total_tiles = (tx_max - tx_min + 1) * (ty_max - ty_min + 1)
    if verbose:
        print(
            "OSM map background (z={0}, {1} tiles): {2} cache hit(s), {3} fetched.".format(
                zoom, total_tiles, cache_hits, api_requests
            )
        )

    return {
        'png_bytes': png_bytes,
        'zoom': int(zoom),
        'x_min_w': float(x_min_w),
        'y_min_w': float(y_min_w),
        'crop_px': float(crop_px),
        'svg_size': int(svg_size),
        'attribution': '© OpenStreetMap contributors',
        'cache_hits': cache_hits,
        'cache_misses': cache_misses,
        'api_requests': api_requests,
    }
