"""Indexed road projections and bounded, directed endpoint access (no graph edits).

Coordinates throughout this API are (lat, lon), in WGS84. Access connectors are
an approximation, not a certified drivable route from an arbitrary map click.
The original SQLite graph and CH indexes are never modified.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time

import numpy as np

from .a3_route_backend import ROUTABLE_HIGHWAYS
from .multi_route_planner import NoRouteError, build_request_snapshot

R = 6371008.8
INDEX_VERSION = 1
INDEX_LOCK = threading.Lock()


class SnapError(NoRouteError):
    """No legal road access within the documented search radius/budget."""


@dataclass(frozen=True)
class SnapOptions:
    role: str = "start"
    radius_m: float = 50.0
    max_candidates: int = 10
    max_access_m: float = 500.0
    heading_deg: float | None = None
    max_heading_delta_deg: float = 90.0

    def validate(self):
        if self.role not in {"start", "end"}:
            raise ValueError("snap role 必须是 start/end")
        if not 0 < self.radius_m <= 500 or not 0 < self.max_access_m <= 500:
            raise ValueError("吸附半径和接入长度必须在 (0,500] 米内")
        if not 1 <= self.max_candidates <= 10:
            raise ValueError("每端候选数必须在 1 到 10 之间")
        if self.heading_deg is not None and not math.isfinite(self.heading_deg):
            raise ValueError("heading_deg 必须有限")
        if not 0 <= self.max_heading_delta_deg <= 180:
            raise ValueError("方向差阈值必须在 0 到 180 度之间")


@dataclass(frozen=True)
class Candidate:
    edge_id: int
    u: str
    v: str
    proj_lon: float
    proj_lat: float
    dist_m: float
    along_m: float
    heading_deg: float
    clamped: bool
    access_node: str
    access_m: float
    direction_ok: bool
    access_path_m: float
    road_length_m: float


def distance_m(a, b):
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlat, dlon = lat2 - lat1, math.radians(b[1] - a[1])
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * R * math.asin(math.sqrt(min(1.0, max(0.0, value))))


def geometry_points(value):
    text = str(value or "").strip()
    if text.startswith("["):
        return [(float(p[1]), float(p[0])) for p in json.loads(text)]
    if not text.upper().startswith("LINESTRING") or "EMPTY" in text.upper():
        return []
    body = text[text.find("(") + 1:text.rfind(")")]
    return [(float(p[1]), float(p[0])) for item in body.split(",") if len(p := item.split()) >= 2]


def project_polyline(coord, points):
    """Nearest segment in a local metre plane; along_m follows u -> v."""
    lat0, lon0 = coord
    scale_x = R * math.cos(math.radians(lat0)) * math.pi / 180
    scale_y = R * math.pi / 180
    xy = [((lon - lon0) * scale_x, (lat - lat0) * scale_y) for lat, lon in points]
    best = None
    walked = 0.0
    for (ax, ay), (bx, by) in zip(xy, xy[1:]):
        dx, dy = bx - ax, by - ay
        length = math.hypot(dx, dy)
        if length <= 1e-9:
            continue
        raw_t = -(ax * dx + ay * dy) / (length * length)
        t = min(1.0, max(0.0, raw_t))
        qx, qy = ax + t * dx, ay + t * dy
        dist = math.hypot(qx, qy)
        if best is None or dist < best[0]:
            best = (dist, lat0 + qy / scale_y, lon0 + qx / scale_x,
                    walked + t * length, math.degrees(math.atan2(dx, dy)) % 360)
        walked += length
    if best is None:
        return None
    return (*best, walked)


def _columns(connection):
    cols = {r[1] for r in connection.execute("PRAGMA table_info(edges)")}
    names = ("source" if "source" in cols else "from_node",
             "target" if "target" in cols else "to_node",
             "geometry" if "geometry" in cols else "geometry_wkt",
             "edge_order" if "edge_order" in cols else "edge_id")
    if not all(n in cols for n in names):
        raise ValueError("路网缺少有向端点、几何或整数边号")
    return names


class RoadSnapper:
    def __init__(self, backend, *, index_dir=None):
        self.backend = backend
        self.database = Path(backend.database).resolve()
        self.index_dir = Path(index_dir) if index_dir else self.database.parents[1].parent / ".a3-route-build" / "snap-index"
        self.index_build_ms = 0.0
        self.index_path = self._ensure_index()

    def _ensure_index(self):
        stat = self.database.stat()
        signature = json.dumps([INDEX_VERSION, str(self.database), stat.st_size, stat.st_mtime_ns])
        digest = hashlib.sha256(signature.encode()).hexdigest()[:20]
        path = self.index_dir / f"{self.database.stem}-{digest}.sqlite"
        with INDEX_LOCK:
            if path.is_file():
                with closing(sqlite3.connect(path)) as c:
                    if c.execute("SELECT signature FROM metadata").fetchone()[0] == signature:
                        return path
            self.index_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            started = time.perf_counter()
            try:
                with closing(sqlite3.connect(self.database)) as source, closing(sqlite3.connect(tmp)) as out:
                    _, _, geometry, key = _columns(source)
                    out.execute("CREATE VIRTUAL TABLE edge_rtree USING rtree(edge_id,min_lon,max_lon,min_lat,max_lat)")
                    out.execute("CREATE TABLE metadata(signature TEXT)")
                    marks = ','.join('?' for _ in ROUTABLE_HIGHWAYS)
                    cursor = source.execute(f"SELECT {key},{geometry} FROM edges WHERE highway IN ({marks})", ROUTABLE_HIGHWAYS)
                    # One streaming build. Queries below only read nearby R-tree hits.
                    try:
                        import shapely
                    except ImportError:
                        shapely = None
                    while rows := cursor.fetchmany(4096):
                        bounds = []
                        if shapely is not None:
                            boxes = shapely.bounds(shapely.from_wkt([r[1] or 'LINESTRING EMPTY' for r in rows], on_invalid='ignore'))
                            bounds = [(int(r[0]), float(b[0]), float(b[2]), float(b[1]), float(b[3]))
                                      for r, b in zip(rows, boxes) if np.all(np.isfinite(b))]
                        else:
                            for edge, wkt in rows:
                                pts = geometry_points(wkt)
                                if len(pts) >= 2:
                                    lats, lons = zip(*pts)
                                    bounds.append((int(edge), min(lons), max(lons), min(lats), max(lats)))
                        out.executemany("INSERT INTO edge_rtree VALUES (?,?,?,?,?)", bounds)
                    out.execute("INSERT INTO metadata VALUES (?)", (signature,))
                    out.commit()
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    tmp.unlink()
            self.index_build_ms = (time.perf_counter() - started) * 1000
        return path

    def snap_candidates(self, coord, options=None, *, allowed=None, component_labels=None):
        options = options or SnapOptions()
        options.validate()
        lat, lon = map(float, coord)
        if not (math.isfinite(lat) and math.isfinite(lon) and -85 < lat < 85 and -180 <= lon <= 180):
            raise ValueError("吸附坐标必须是有效 WGS84 经纬度")
        if allowed is not None and len(allowed) != len(self.backend.edge_ids):
            raise ValueError("吸附边过滤掩码与路网不匹配")
        dy = math.degrees(options.radius_m / R)
        dx = dy / math.cos(math.radians(lat))
        with closing(sqlite3.connect(self.index_path)) as c:
            ids = [int(r[0]) for r in c.execute(
                "SELECT edge_id FROM edge_rtree WHERE max_lon>=? AND min_lon<=? AND max_lat>=? AND min_lat<=?",
                (lon - dx, lon + dx, lat - dy, lat + dy))]
        candidates = []
        with closing(sqlite3.connect(self.database)) as c:
            source, target, geometry, key = _columns(c)
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                marks = ','.join('?' for _ in batch)
                rows = c.execute(f"SELECT {key},{source},{target},{geometry} FROM edges WHERE {key} IN ({marks})", batch)
                for edge, u, v, wkt in rows:
                    pos = self.backend.edge_position_by_id.get(int(edge))
                    if pos is None or (allowed is not None and not allowed[pos]):
                        continue
                    u, v = str(u), str(v)
                    pts = geometry_points(wkt)
                    if len(pts) < 2:
                        continue
                    # Some OSM reverse arcs reuse the forward WKT. Orient by graph endpoints.
                    ucoord, vcoord = self.backend.coordinates[u], self.backend.coordinates[v]
                    forward = distance_m(pts[0], ucoord) + distance_m(pts[-1], vcoord)
                    reverse = distance_m(pts[-1], ucoord) + distance_m(pts[0], vcoord)
                    if reverse < forward:
                        pts.reverse()
                    # Broken geometry must not create a phantom access connection.
                    if distance_m(pts[0], ucoord) > 5 or distance_m(pts[-1], vcoord) > 5:
                        continue
                    projection = project_polyline((lat, lon), pts)
                    if projection is None:
                        continue
                    dist, qlat, qlon, along, heading, total = projection
                    if dist > options.radius_m + 1e-6:
                        continue
                    heading_ok = options.heading_deg is None or abs((heading - options.heading_deg + 180) % 360 - 180) <= options.max_heading_delta_deg
                    for node, remaining in ((u, along), (v, total - along)):
                        # Interior of a single directed edge: depart toward v, arrive from u.
                        direction_ok = heading_ok and (remaining <= 0.05 or
                            (options.role == 'start' and node == v) or
                            (options.role == 'end' and node == u))
                        access = distance_m((lat, lon), self.backend.coordinates[node])
                        access_path = dist + remaining
                        if access_path > options.max_access_m + 1e-6:
                            continue
                        candidates.append(Candidate(int(edge), u, v, qlon, qlat, dist, along,
                            heading, along <= 0.05 or total - along <= 0.05, node, access,
                            direction_ok, access_path, total))
        # Keep directed arcs, including reverse arcs, distinct in this public list.
        candidates.sort(key=lambda p: (not p.direction_ok, p.access_path_m, p.dist_m, p.edge_id, p.access_node))
        # Junctions have many arcs sharing one endpoint. They must not occupy
        # every slot and hide the next road. Keep one representative per legal
        # access node first, then fill spare slots with distinct directed arcs.
        representatives, remainder, nodes = [], [], set()
        for candidate in candidates:
            if candidate.direction_ok and candidate.access_node not in nodes:
                representatives.append(candidate)
                nodes.add(candidate.access_node)
            else:
                remainder.append(candidate)
        if component_labels is not None:
            groups, diverse, other = set(), [], []
            for candidate in representatives:
                component = int(component_labels[self.backend.node_index[candidate.access_node]])
                if component not in groups:
                    groups.add(component)
                    diverse.append(candidate)
                else:
                    other.append(candidate)
            representatives = diverse + other
        return (representatives + remainder)[:options.max_candidates]


def get_snapper(backend):
    # Owned by backend lifetime; no process-global reference retains large road graphs.
    with INDEX_LOCK:
        cached = getattr(backend, '_road_snapper', None)
    if cached is None:
        candidate = RoadSnapper(backend)
        with INDEX_LOCK:
            if getattr(backend, '_road_snapper', None) is None:
                backend._road_snapper = candidate
            cached = backend._road_snapper
    return cached


def snap_candidates(coord, options=None, *, backend, allowed=None):
    return get_snapper(backend).snap_candidates(coord, options, allowed=allowed)


def _access_candidates(candidates, limit=5):
    seen = set()
    result = []
    for candidate in candidates:
        if candidate.direction_ok and candidate.access_node not in seen:
            result.append(candidate)
            seen.add(candidate.access_node)
        if len(result) == limit:
            break
    return result


def _weak_components(backend, allowed):
    """Cheap necessary condition, cached for two filtered graph masks.

    Equal labels do NOT prove directed reachability; those pairs still run the
    native directed query. Different labels prove no route can exist.
    """
    key = hashlib.sha256(np.ascontiguousarray(allowed, dtype=np.bool_).tobytes()).digest()
    with backend.query_lock:
        cache = getattr(backend, '_snap_components', {})
        if key in cache:
            return cache[key]
        parent = list(range(len(backend.node_ids)))
        size = [1] * len(parent)
        def root(v):
            while parent[v] != v:
                parent[v] = parent[parent[v]]
                v = parent[v]
            return v
        for pos in np.flatnonzero(allowed):
            a, b = root(int(backend.edge_sources[pos])), root(int(backend.indices[pos]))
            if a != b:
                if size[a] < size[b]:
                    a, b = b, a
                parent[b] = a
                size[a] += size[b]
        labels = np.fromiter((root(i) for i in range(len(parent))), dtype=np.int64, count=len(parent))
        if len(cache) >= 2:
            cache.pop(next(iter(cache)))
        cache[key] = labels
        backend._snap_components = cache
        return labels


def plan_with_snapping(backend, start_coord, end_coord, planner, *, options=None,
                       radii=(50.0, 300.0, 500.0), allowed=None,
                       start_heading_deg=None, end_heading_deg=None):
    """Call the existing planner; retry only genuine NoRouteError failures.

    First feasible pair wins. This is bounded endpoint access, not a global
    shortest route over every possible access pair. A failed full planner
    (including vehicle hard constraints) tries another pair without relaxing it.
    """
    started = time.perf_counter()
    if not radii or any(not math.isfinite(r) or not 0 < r <= 500 for r in radii):
        raise ValueError("吸附搜索半径必须在 (0,500] 米内")
    if allowed is None:
        snapshot_keys = {'departure_time', 'traffic_slot', 'traffic_events', 'avoid_highway',
            'avoid_toll', 'avoid_traffic', 'hard_avoid_traffic', 'use_observed_speed', 'vehicle'}
        snap_options = {k: v for k, v in (options or {}).items() if k in snapshot_keys}
        allowed = build_request_snapshot(backend, 'fastest', **snap_options)['allowed']
    index_was_ready = getattr(backend, '_road_snapper', None) is not None
    snapper = get_snapper(backend)
    planner_ms = 0.0
    attempted = set()
    failures = []
    counts = {'start': 0, 'end': 0}
    first_pair = None
    probe_weights = None
    component_labels = None
    seen_start_nodes, seen_end_nodes = set(), set()
    for radius in radii:
        def access_at(coord, role, heading, seen):
            choices = _access_candidates(snapper.snap_candidates(coord,
                SnapOptions(role, radius, heading_deg=heading), allowed=allowed,
                component_labels=component_labels), limit=10)
            # On expansion, retain the nearest endpoint and explore new ones;
            # otherwise a larger radius would keep retrying the same tiny island.
            if seen and choices:
                choices = choices[:1] + [p for p in choices[1:] if p.access_node not in seen] + [p for p in choices[1:] if p.access_node in seen]
            selected = choices[:5]
            seen.update(p.access_node for p in selected)
            return selected
        starts = access_at(start_coord, 'start', start_heading_deg, seen_start_nodes)
        ends = access_at(end_coord, 'end', end_heading_deg, seen_end_nodes)
        counts = {'start': len(starts), 'end': len(ends)}
        # Prioritise nearby roads, then short access. At most 5 x 5 per radius.
        pairs = sorted(((s, e) for s in starts for e in ends), key=lambda pair:
            (max(starts.index(pair[0]), ends.index(pair[1])),
             starts.index(pair[0]) + ends.index(pair[1]), pair[0].access_m + pair[1].access_m))
        for s, e in pairs:
            pair = (s.access_node, e.access_node)
            if pair in attempted:
                continue
            if first_pair is None:
                first_pair = pair
            attempted.add(pair)
            query_started = time.perf_counter()
            try:
                if failures and hasattr(backend, 'request_astar_session'):
                    if component_labels is None:
                        component_labels = _weak_components(backend, allowed)
                    if component_labels[backend.node_index[pair[0]]] != component_labels[backend.node_index[pair[1]]]:
                        raise NoRouteError('当前硬约束过滤后的路网中，两个接入点位于不同连通分量')
                    if probe_weights is None:
                        probe_weights = np.where(allowed, backend.distances_m, 1.0e15)
                    # Reachability depends on the directed allowed graph, not on
                    # scenic/time/energy weights. No CH index is edited here.
                    with backend.request_astar_session(probe_weights) as session:
                        probe = session.plan(*pair, probe_weights, include_edge_details=False)
                    if not probe.get('path') or any(not allowed[backend.edge_position_by_id[int(edge)]] for edge in probe['edge_ids']):
                        raise NoRouteError('当前硬约束过滤后的有向路网中，此接入组合不连通')
                result = planner(*pair)
                if not result.get('routes'):
                    raise NoRouteError('接入节点之间没有路线')
            except NoRouteError as error:
                failures.append(str(error))
                continue
            finally:
                planner_ms += (time.perf_counter() - query_started) * 1000
            total_ms = (time.perf_counter() - started) * 1000
            access_distance = s.access_path_m + e.access_path_m
            for route in result['routes']:
                route['access_distance_m'] = access_distance
                route['access_distance_is_estimate'] = True
                if route.get('distance_m') is not None:
                    route['distance_with_access_m'] = float(route['distance_m']) + access_distance
            meta = {
                'snap_start_edge': s.edge_id, 'snap_start_node': s.access_node, 'snap_start_m': s.dist_m,
                'snap_end_edge': e.edge_id, 'snap_end_node': e.access_node, 'snap_end_m': e.dist_m,
                'snap_fallback_used': pair != first_pair or radius != radii[0],
                'snap_candidate_count': counts, 'snap_attempt_count': len(attempted),
                'snap_radius_m': radius, 'snap_ms': total_ms - planner_ms,
                'snap_total_ms': total_ms, 'snap_route_check_ms': planner_ms,
                'snap_index_build_ms': 0.0 if index_was_ready else snapper.index_build_ms,
                'snap_start': {'click': {'lat': start_coord[0], 'lon': start_coord[1]}, **asdict(s)},
                'snap_end': {'click': {'lat': end_coord[0], 'lon': end_coord[1]}, **asdict(e)},
                'snap_access_model': 'directed_road_endpoints_v1',
                'snap_metrics_scope': 'route metrics exclude approximate access connectors',
                'snap_access_distance_m': access_distance,
            }
            return result, meta
    reason = failures[-1] if failures else f'点击位置 {radii[-1]:g} 米内没有满足方向和硬约束的道路接入点'
    error = SnapError(f'有界道路接入失败（尝试 {len(attempted)} 组）：{reason}')
    total_ms = (time.perf_counter() - started) * 1000
    error.snap_info = {'snap_attempt_count': len(attempted), 'snap_candidate_count': counts,
                       'snap_radius_m': radii[-1], 'snap_ms': total_ms - planner_ms,
                       'snap_total_ms': total_ms, 'snap_route_check_ms': planner_ms,
                       'snap_first_failure': failures[0] if failures else reason}
    raise error


# ---------------------------------------------------------------------------
# Compatibility path: nearest allowed node, no road projection / no candidates.
# Product and experiments use this single wrapper so endpoint handling is one
# code path while the snap policy remains the original nearest-node policy.
# ---------------------------------------------------------------------------

def _resolve_coord(backend, value):
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return (float(value[0]), float(value[1])), None
    node = str(value)
    if node not in backend.coordinates:
        raise ValueError(f"节点不存在：{node}")
    lat, lon = backend.coordinates[node]
    return (float(lat), float(lon)), node


def nearest_node_snap(backend, coord, *, options=None):
    options = options or {}
    snapshot_options = {k: options[k] for k in (
        "departure_time", "traffic_slot", "traffic_events",
        "avoid_highway", "avoid_toll", "avoid_traffic",
        "hard_avoid_traffic", "use_observed_speed", "vehicle",
    ) if k in options}
    allowed = np.asarray(build_request_snapshot(
        backend, "fastest", **snapshot_options,
    )["allowed"], dtype=np.bool_)
    if not np.any(allowed):
        raise SnapError("当前禁行条件下没有可接入的道路节点")
    node_indices = np.unique(np.concatenate((
        np.asarray(backend.edge_sources[allowed], dtype=np.int64),
        np.asarray(backend.indices[allowed], dtype=np.int64),
    )))
    lat, lon = map(math.radians, coord)
    lats = np.radians(np.asarray(backend.lats[node_indices], dtype=np.float64))
    lons = np.radians(np.asarray(backend.lons[node_indices], dtype=np.float64))
    dlat = lats - lat
    dlon = (lons - lon) * np.cos((lats + lat) * 0.5)
    distances = R * np.sqrt(dlat * dlat + dlon * dlon)
    best = int(np.argmin(distances))
    node = str(backend.node_ids[int(node_indices[best])])
    return node, float(distances[best])


def plan_with_nearest_snapping(backend, start, end, planner, *, options=None, start_heading_deg=None, end_heading_deg=None):
    """Single endpoint path for product and experiments.

    Search still uses the original nearest allowed node.  Callers pass either a
    (lat, lon) tuple or an existing node id; metadata keeps the same top-level
    keys as plan_with_snapping so response/CSV handling has one branch.
    """
    started = time.perf_counter()
    start_coord, start_input_node = _resolve_coord(backend, start)
    end_coord, end_input_node = _resolve_coord(backend, end)
    try:
        start_node, start_m = nearest_node_snap(backend, start_coord, options=options)
        end_node, end_m = nearest_node_snap(backend, end_coord, options=options)
    except NoRouteError as error:
        setattr(error, "snap_info", {
            "snap_attempt_count": 0,
            "snap_candidate_count": {"start": 0, "end": 0},
            "snap_radius_m": None,
            "snap_ms": (time.perf_counter() - started) * 1000,
            "snap_access_model": "nearest_node_v1",
        })
        raise
    result = planner(start_node, end_node)
    if not result.get("routes"):
        raise NoRouteError("接入节点之间没有路线")
    meta = {
        "snap_start_edge": None,
        "snap_start_node": start_node,
        "snap_start_m": round(start_m, 3),
        "snap_end_edge": None,
        "snap_end_node": end_node,
        "snap_end_m": round(end_m, 3),
        "snap_fallback_used": False,
        "snap_candidate_count": {"start": 1, "end": 1},
        "snap_attempt_count": 1,
        "snap_radius_m": None,
        "snap_ms": (time.perf_counter() - started) * 1000,
        "snap_index_build_ms": 0.0,
        "snap_start": {
            "click": {"lat": start_coord[0], "lon": start_coord[1]},
            "node": start_node,
            "access_node": start_node,
            "access_m": round(start_m, 3),
        },
        "snap_end": {
            "click": {"lat": end_coord[0], "lon": end_coord[1]},
            "node": end_node,
            "access_node": end_node,
            "access_m": round(end_m, 3),
        },
        "snap_access_model": "nearest_node_v1",
        "snap_metrics_scope": "route metrics exclude endpoint snap distance",
    }
    if start_input_node:
        meta["snap_start_input_node"] = start_input_node
    if end_input_node:
        meta["snap_end_input_node"] = end_input_node
    return result, meta
