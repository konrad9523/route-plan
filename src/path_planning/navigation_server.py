"""Local server for the G4 vehicle-navigation demo.

The server keeps the three regional road indexes on the server side and exposes
only the requested bounding box to the browser. It intentionally uses the
Python standard library so the project can be started with one double click.
"""

from __future__ import annotations

from contextlib import closing
import gzip
import heapq
import json
import math
import numpy as np
import os
import re
import sqlite3
import threading
import time
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .a3_route_backend import ROUTABLE_HIGHWAYS, close_backends, get_backend
from .external_routes import query_routes
from .multi_route_planner import (
    NoRouteError, plan_alternative_routes, plan_objective_routes, plan_reroute,
)
from .network_traffic import (
    build_network_scenario, merge_traffic_events, scenario_summary,
)
from .route_snapping import SnapOptions, snap_candidates, plan_with_snapping, plan_with_nearest_snapping, nearest_node_snap


ROOT = Path(os.environ.get("G4_DESKTOP_ROOT", Path(__file__).resolve().parents[2]))
DATA_ROOT = Path(os.environ.get("G4_DATA_ROOT", ROOT / "data"))
FRONTEND_ROOT = ROOT / "web"
DATASET_DB_FILES = {
    "guangdong": DATA_ROOT / "server" / "guangdong-roads.sqlite",
    "shenzhen": DATA_ROOT / "server" / "shenzhen-roads.sqlite",
    "nanshan": DATA_ROOT / "server" / "nanshan-roads.sqlite",
}
DATASET_NAMES = {
    "guangdong": "广东省路网",
    "shenzhen": "深圳市路网",
    "nanshan": "南山区路网",
}
SCENARIO_CACHE: dict[tuple[str, int, int, str], dict] = {}
SCENARIO_CACHE_LOCK = threading.Lock()
SCENARIO_CACHE_LIMIT = 16


def get_cached_scenario(backend, dataset: str, level: str, seed: int, time_step: int) -> dict:
    key = (dataset, int(seed), int(time_step), level)
    with SCENARIO_CACHE_LOCK:
        scenario = SCENARIO_CACHE.get(key)
        if scenario is None:
            scenario = build_network_scenario(
                backend, seed=seed, time_step=time_step, level=level,
            )
            if len(SCENARIO_CACHE) >= SCENARIO_CACHE_LIMIT:
                SCENARIO_CACHE.pop(next(iter(SCENARIO_CACHE)))
            SCENARIO_CACHE[key] = scenario
        return scenario


def scenario_edge_payload(backend, scenario: dict, closed_edge_ids=()) -> dict:
    events = {
        int(event["edge_id"]): {
            "edge_id": int(event["edge_id"]),
            "travel_time_factor": float(event.get("travel_time_factor", 1.0)),
            "closed": bool(event.get("closed")),
        }
        for event in (scenario or {}).get("events", [])
    }
    closures = {int(edge_id) for edge_id in closed_edge_ids}
    for edge_id in closures:
        if edge_id in events:
            events[edge_id]["closed"] = True
        else:
            events[edge_id] = {
                "edge_id": edge_id,
                "travel_time_factor": 1.0,
                "closed": True,
            }
    details = backend._edge_details([int(edge_id) for edge_id in events])
    by_id = {int(detail["edge_order"]): detail for detail in details}
    edges = []
    min_lat = min_lon = float("inf")
    max_lat = max_lon = float("-inf")
    for event in events.values():
        edge_id = int(event["edge_id"])
        detail = by_id.get(edge_id, {})
        geometry = detail.get("geometry") or []
        for point in geometry:
            min_lat = min(min_lat, float(point["lat"]))
            max_lat = max(max_lat, float(point["lat"]))
            min_lon = min(min_lon, float(point["lon"]))
            max_lon = max(max_lon, float(point["lon"]))
        edges.append({
            "edge_id": edge_id,
            "travel_time_factor": float(event.get("travel_time_factor", 1.0)),
            "closed": bool(event.get("closed")),
            "distance_m": round(float(detail.get("distance", 0.0)), 3),
            "geometry": geometry,
        })
    bounds = None
    if edges and min_lat < float("inf"):
        bounds = [min_lat, min_lon, max_lat, max_lon]
    return {
        "scenario": scenario_summary(scenario),
        "edges": edges,
        "bounds": bounds,
        "closure_count": len(closures),
    }
CH_EVENT_FILES = {
    "guangdong": DATA_ROOT / "ch-events-guangdong.json",
}
GRAPH_CACHE: dict[str, dict] = {}
CH_REPLAY_CACHE: dict[str, dict] = {}
HOST = os.environ.get("G4_HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
PORT = int(os.environ.get("PORT", "5173"))
SERVICE_VERSION = "2026-11-26-1"
ROUTE_SCHEMA_VERSION = "a2-route-v1"
STARTUP_STATE = {"status": "starting", "stage": "starting", "message": "正在启动本地导航服务…", "error": None}
STARTUP_LOCK = threading.Lock()
STARTUP_THREAD: threading.Thread | None = None
ROUTE_PROFILES = {
    "最快": "fastest",
    "最短": "shortest",
    "少红绿灯": "signals",
    "省能耗": "efficient",
    "省油": "efficient",
    "风景": "scenic",
    "充电站偏好": "charging",
}
PROFILE_LABELS = {
    "fastest": "最快",
    "shortest": "最短",
    "signals": "少红绿灯",
    "efficient": "省能耗估算",
    "scenic": "风景偏好",
    "charging": "沿线充电站偏好",
}


def error_payload(error_code: str, message: object, **extra) -> dict:
    return {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "error_code": error_code,
        "error": str(message),
        **extra,
    }


def load_sqlite_metadata(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        table = "metadata" if "metadata" in tables else "meta" if "meta" in tables else None
        if table is None:
            return {}
        rows = connection.execute(f"SELECT key, value FROM {table}").fetchall()
    metadata = {str(key): str(value) for key, value in rows}
    metadata.setdefault("dataset", metadata.get("region", ""))
    metadata.setdefault("node_count", metadata.get("converted_nodes", "0"))
    metadata.setdefault("edge_count", metadata.get("converted_edges", "0"))
    return metadata


def load_ch_replay(dataset: str) -> dict:
    """Return sampled CH events with node IDs resolved to WGS84 coordinates."""
    if dataset in CH_REPLAY_CACHE:
        return CH_REPLAY_CACHE[dataset]
    event_file = CH_EVENT_FILES.get(dataset)
    database = DATASET_DB_FILES.get(dataset)
    if not event_file or not event_file.exists():
        raise ValueError(f"{DATASET_NAMES.get(dataset, dataset)}暂无 CH 预处理回放数据")
    if not database or not database.exists():
        raise ValueError(f"{DATASET_NAMES.get(dataset, dataset)}路网数据库不可用")

    payload = json.loads(event_file.read_text(encoding="utf-8"))
    events = payload.get("events", [])
    node_ids: set[str] = set()
    for event in events:
        contracted = event.get("contracted_node") or {}
        if isinstance(contracted, dict) and contracted.get("id") is not None:
            node_ids.add(str(contracted["id"]))
        for shortcut in event.get("shortcuts_added", []):
            for key in ("from_id", "to_id"):
                if shortcut.get(key) is not None:
                    node_ids.add(str(shortcut[key]))

    coordinates: dict[str, dict[str, float]] = {}
    with closing(sqlite3.connect(database)) as connection:
        node_list = list(node_ids)
        for offset in range(0, len(node_list), 900):
            chunk = node_list[offset:offset + 900]
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                f"SELECT node_id, lon, lat FROM nodes WHERE node_id IN ({placeholders})",
                chunk,
            ).fetchall()
            coordinates.update({
                str(node_id): {"lat": float(lat), "lon": float(lon)}
                for node_id, lon, lat in rows
            })

    result = dict(payload)
    result["schema_version"] = 2
    result["coordinate_system"] = "WGS84"
    result["nodes"] = coordinates
    result["resolved_nodes"] = len(coordinates)
    result["unresolved_nodes"] = len(node_ids) - len(coordinates)
    CH_REPLAY_CACHE[dataset] = result
    return result


def geographic_distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    radius = 6371008.8
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlat = math.radians(b[0] - a[0])
    dlon = math.radians(b[1] - a[1])
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.atan2(math.sqrt(value), math.sqrt(max(0.0, 1 - value)))


def point_to_segment_distance(point: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    latitude_scale = math.cos(math.radians(point[0]))
    ax, ay = (a[1] - point[1]) * latitude_scale, a[0] - point[0]
    bx, by = (b[1] - point[1]) * latitude_scale, b[0] - point[0]
    denominator = bx * bx + by * by
    ratio = max(0.0, min(1.0, (ax * bx + ay * by) / denominator)) if denominator else 0.0
    projected = (point[0] + by * ratio, point[1] + (bx * ratio) / latitude_scale)
    return geographic_distance(point, projected)


def _edge_columns(connection: sqlite3.Connection) -> tuple[str, str, str, str]:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(edges)")}
    source = "source" if "source" in columns else "from_node"
    target = "target" if "target" in columns else "to_node"
    geometry = "geometry" if "geometry" in columns else "geometry_wkt"
    edge_key = "edge_order" if "edge_order" in columns else "edge_id"
    if source not in columns or target not in columns or geometry not in columns:
        raise ValueError("路网 edges 表缺少端点或几何字段")
    if edge_key not in columns:
        raise ValueError("路网 edges 表缺少空间索引关联字段")
    return source, target, geometry, edge_key


def _geometry_points(value: str) -> list[tuple[float, float]]:
    text = str(value or "").strip()
    if not text:
        return []
    if text.startswith("["):
        return [(float(item[1]), float(item[0])) for item in json.loads(text)]
    if "EMPTY" in text.upper() or "(" not in text or ")" not in text:
        return []
    body = text[text.find("(") + 1:text.rfind(")")]
    points = []
    for item in body.split(","):
        parts = item.strip(" ()").split()
        if len(parts) >= 2:
            points.append((float(parts[1]), float(parts[0])))
    return points


def load_route_graph(dataset: str) -> dict:
    if dataset in GRAPH_CACHE:
        return GRAPH_CACHE[dataset]
    database = DATASET_DB_FILES.get(dataset)
    if not database or not database.exists():
        raise ValueError(f"数据集不可用：{dataset}")
    started = time.perf_counter()
    with closing(sqlite3.connect(database)) as connection:
        source_column, target_column, _, _ = _edge_columns(connection)
        coordinates = {
            str(node_id): (float(lat), float(lon))
            for node_id, lon, lat in connection.execute("SELECT node_id, lon, lat FROM nodes")
        }
        adjacency: dict[str, list[dict]] = {}
        highway_marks = ",".join("?" for _ in ROUTABLE_HIGHWAYS)
        for source, target, length, highway, name in connection.execute(
            f"SELECT {source_column}, {target_column}, length_m, highway, name "
            f"FROM edges WHERE highway IN ({highway_marks})",
            ROUTABLE_HIGHWAYS,
        ):
            source, target = str(source), str(target)
            if source not in coordinates or target not in coordinates:
                continue
            adjacency.setdefault(source, []).append({
                "to": target,
                "distance": float(length or 0),
                "highway": highway or "",
                "name": name or "OSM 道路",
            })
    graph = {"coordinates": coordinates, "adjacency": adjacency, "loaded_ms": (time.perf_counter() - started) * 1000}
    GRAPH_CACHE[dataset] = graph
    return graph


def snap_graph_node(
    dataset: str,
    coords: tuple[float, float],
    *,
    coordinates: dict[str, tuple[float, float]] | None = None,
    backend=None,
    avoid_highway: bool = False,
    avoid_toll: bool = False,
    role: str = "start",
) -> tuple[str, float]:
    """Compatibility adapter for the unified nearest-node snapping policy."""
    if backend is None:
        database = DATASET_DB_FILES.get(dataset)
        if not database or not database.exists():
            raise ValueError(f"数据集不可用：{dataset}")
        backend = get_backend(dataset, database)
    node, distance = nearest_node_snap(
        backend, coords,
        options={"avoid_highway": avoid_highway, "avoid_toll": avoid_toll},
    )
    return node, distance


def build_legacy_route_response(
    backend,
    dataset: str,
    start_id: str,
    end_id: str,
    start_distance: float,
    end_distance: float,
    algorithm: str,
    *,
    profile: str,
    capture_snapshots: bool,
    request_started: float,
    avoid_highway: bool = False,
    avoid_traffic: bool = False,
    avoid_toll: bool = False,
    use_observed_speed: bool = False,
    prefer_scenic: bool = False,
    prefer_charging: bool = False,
    snap_info: dict | None = None,
) -> dict:
    """Keep the original navigation endpoint on the selected A3 algorithm.

    The A2 multi-route planner intentionally uses a request-scoped A* session
    to generate and compare candidate routes.  The existing A4 map, however,
    must continue to honor its selected algorithm and its algorithm-specific
    search trace.  Keeping this response path separate prevents the two
    contracts from silently changing each other's behavior.
    """
    result = backend.plan(
        start_id,
        end_id,
        algorithm,
        capture_snapshots=capture_snapshots,
        profile=profile,
        avoid_highway=avoid_highway,
        avoid_traffic=avoid_traffic,
        avoid_toll=avoid_toll,
        use_observed_speed=use_observed_speed,
        prefer_scenic=prefer_scenic,
        prefer_charging=prefer_charging,
    )
    if not result.get("path"):
        raise ValueError("当前广东路网中没有找到可行路径")

    coordinate_index = backend.coordinates
    visible_node_ids: set[str] = set(result.get("path", []))
    for snapshot in result.get("snapshots", []):
        visible_node_ids.update(snapshot.get("expandedDelta", []))
        visible_node_ids.update(snapshot.get("frontier", []))
    nodes = {
        node_id: {
            "lat": coordinate_index[node_id][0],
            "lon": coordinate_index[node_id][1],
        }
        for node_id in visible_node_ids
        if node_id in coordinate_index
    }
    return {
        **result,
        **(snap_info or {}),
        "schema_version": ROUTE_SCHEMA_VERSION,
        "service_version": SERVICE_VERSION,
        "nodes": nodes,
        "start": {
            "id": start_id,
            "lat": coordinate_index[start_id][0],
            "lon": coordinate_index[start_id][1],
            "snap_distance": start_distance,
        },
        "end": {
            "id": end_id,
            "lat": coordinate_index[end_id][0],
            "lon": coordinate_index[end_id][1],
            "snap_distance": end_distance,
        },
        "algorithm": algorithm,
        "algorithm_used": result.get("algorithm", algorithm),
        "dataset": dataset,
        "selected_profile": profile,
        "server_ms": round((time.perf_counter() - request_started) * 1000, 3),
        "graph_load_ms": round(backend.loaded_ms, 3),
    }


def _nearest_snap_info(
    start_id: str, start_distance: float,
    end_id: str, end_distance: float,
    start_coords: tuple[float, float], end_coords: tuple[float, float],
    started: float,
) -> dict:
    return {
        "snap_start_edge": None,
        "snap_start_node": start_id,
        "snap_start_m": round(start_distance, 3),
        "snap_end_edge": None,
        "snap_end_node": end_id,
        "snap_end_m": round(end_distance, 3),
        "snap_fallback_used": False,
        "snap_candidate_count": {"start": 1, "end": 1},
        "snap_attempt_count": 1,
        "snap_radius_m": None,
        "snap_ms": round((time.perf_counter() - started) * 1000, 3),
        "snap_start": {
            "click": {"lat": start_coords[0], "lon": start_coords[1]},
            "node": start_id,
            "access_node": start_id,
            "access_m": round(start_distance, 3),
        },
        "snap_end": {
            "click": {"lat": end_coords[0], "lon": end_coords[1]},
            "node": end_id,
            "access_node": end_id,
            "access_m": round(end_distance, 3),
        },
        "snap_access_model": "nearest_node_v1",
        "snap_metrics_scope": "route metrics exclude endpoint snap distance",
    }


def edge_cost(edge: dict, options: dict) -> float:
    if options.get("avoid_highway") and edge["highway"] in {"motorway", "motorway_link"}:
        return math.inf
    distance = edge["distance"]
    mode = options.get("route_mode", "最快")
    if mode == "最快" and edge["highway"] in {"motorway", "trunk"}:
        return distance * 0.86
    if mode == "省油":
        return distance * (0.92 if edge["highway"] in {"motorway", "trunk"} else 1.08)
    return distance


def search_route(
    graph: dict,
    start: str,
    target: str,
    algorithm: str,
    options: dict,
    *,
    capture_snapshots: bool = False,
) -> dict:
    coordinates = graph["coordinates"]
    adjacency = graph["adjacency"]
    heuristic_enabled = algorithm in {"A*", "双向 A*"}
    expanded: list[str] = []
    snapshots: list[dict] = []
    pending: list[str] = []
    g_score = {start: 0.0}
    came_from: dict[str, tuple[str, dict]] = {}
    queue: list[tuple[float, int, str]] = [(0.0, 0, start)]
    sequence = 1
    while queue:
        _, _, current = heapq.heappop(queue)
        if current in expanded:
            continue
        expanded.append(current)
        if capture_snapshots:
            pending.append(current)
        if current == target:
            break
        for edge in adjacency.get(current, []):
            cost = edge_cost(edge, options)
            if not math.isfinite(cost):
                continue
            next_node = edge["to"]
            next_score = g_score[current] + cost
            if next_score >= g_score.get(next_node, math.inf):
                continue
            g_score[next_node] = next_score
            came_from[next_node] = (current, edge)
            heuristic = geographic_distance(coordinates[next_node], coordinates[target]) if heuristic_enabled else 0
            heapq.heappush(queue, (next_score + heuristic, sequence, next_node))
            sequence += 1
        if capture_snapshots and (len(pending) >= 25 or current == target):
            frontier = list(dict.fromkeys(item[2] for item in sorted(queue)[:160] if item[2] not in expanded))
            snapshots.append({"current": current, "expandedDelta": pending, "frontier": frontier, "frontierCount": len(frontier)})
            pending = []
    if capture_snapshots and pending:
        snapshots.append({"current": pending[-1], "expandedDelta": pending, "frontier": [], "frontierCount": 0})
    if target not in came_from and start != target:
        return {"path": [], "edges": [], "snapshots": snapshots, "expanded": len(expanded)}
    path = [target]
    edges: list[dict] = []
    cursor = target
    while cursor != start:
        previous, edge = came_from[cursor]
        path.append(previous)
        edges.append({"distance": edge["distance"], "name": edge["name"], "highway": edge["highway"]})
        cursor = previous
    path.reverse()
    edges.reverse()
    return {"path": path, "edges": edges, "snapshots": snapshots, "expanded": len(expanded)}


DATASET_METADATA = {
    dataset: {**load_sqlite_metadata(path), "dataset": dataset}
    for dataset, path in DATASET_DB_FILES.items()
}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND_ROOT), **kwargs)

    def send_json(self, status: int, payload: dict, *, cache_seconds: int = 0) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        compressed = False
        if len(body) >= 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower():
            body = gzip.compress(body, compresslevel=6)
            compressed = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Accept, Content-Type")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", f"public, max-age={cache_seconds}" if cache_seconds else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        if parsed.path == "/api/startup/retry":
            started = _start_backend_warmup()
            with STARTUP_LOCK:
                state = dict(STARTUP_STATE)
            self.send_json(HTTPStatus.ACCEPTED if started else HTTPStatus.OK, state)
            return
        if parsed.path == "/api/external-routes":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                start = payload.get("start") or {}
                end = payload.get("end") or {}
                result = query_routes(
                    (float(start["lon"]), float(start["lat"])),
                    (float(end["lon"]), float(end["lat"])),
                    providers=payload.get("providers") or ("osrm", "valhalla"),
                )
                if payload.get("run_id") is not None:
                    result["run_id"] = str(payload["run_id"])
                self.send_json(HTTPStatus.OK, result, cache_seconds=0)
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {
                    "error": str(error),
                    "status": "invalid_request",
                })
            except Exception as error:  # Keep external failures JSON-shaped.
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "error": str(error),
                    "status": "service_error",
                })
            return
        reroute_request = parsed.path == "/api/v1/routes/reroute"
        if parsed.path not in {"/api/route", "/api/v1/routes/multi", "/api/v1/routes/reroute"}:
            self.send_json(HTTPStatus.NOT_FOUND, error_payload("NOT_FOUND", "接口不存在"))
            return
        with STARTUP_LOCK:
            startup = dict(STARTUP_STATE)
        if startup["status"] != "ready":
            self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, error_payload(
                "GRAPH_LOADING",
                startup.get("message") or "路网仍在加载，请稍后重试",
                startup=startup,
            ))
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是 JSON 对象")
            dataset = payload.get("dataset", "guangdong")
            if dataset != "guangdong":
                raise ValueError("A4 导航固定使用广东省路网")
            start = payload.get("start") or {}
            end = payload.get("end") or {}
            start_coords = (float(start["lat"]), float(start["lon"]))
            end_coords = (float(end["lat"]), float(end["lon"]))
            algorithm = str(payload.get("algorithm", "A*"))
            if algorithm not in {"Dijkstra", "A*", "双向 A*", "CH"}:
                raise ValueError("不支持的搜索算法")
            options = payload.get("options") or {}
            include_snapshots = payload.get("include_snapshots") is True
            mode = str(options.get("route_mode", "最快"))
            selected_profile = ROUTE_PROFILES.get(mode)
            if not selected_profile:
                raise ValueError(f"不支持的路线目标：{mode}")
            avoid_highway = bool(options.get("avoid_highway"))
            avoid_traffic = bool(options.get("avoid_traffic"))
            hard_avoid_traffic = bool(options.get("hard_avoid_traffic"))
            avoid_toll = bool(options.get("avoid_toll"))
            use_observed_speed = bool(options.get("use_observed_speed"))
            prefer_scenic = bool(options.get("prefer_scenic"))
            prefer_charging = bool(options.get("prefer_charging"))
            require_charging = bool(options.get("require_charging"))
            vehicle_range_km = options.get("vehicle_range_km")
            reserve_range_km = options.get("reserve_range_km", 0.0)
            vehicle = options.get("vehicle", payload.get("vehicle", {})) or {}
            if not isinstance(vehicle, dict):
                raise ValueError("vehicle 必须是 JSON 对象")
            for key in ("mass_kg", "rolling_resistance", "drag_area_m2",
                        "drivetrain_efficiency", "regen_efficiency",
                        "auxiliary_power_w", "battery_capacity_kwh"):
                if key in vehicle:
                    try:
                        vehicle[key] = float(vehicle[key])
                    except (TypeError, ValueError):
                        raise ValueError(f"vehicle.{key} 必须是数字") from None
            route_count = int(payload.get("route_count", 1 if reroute_request else 4))
            if not 1 <= route_count <= 4:
                raise ValueError("route_count 必须在 1 到 4 之间")
            candidate_strategy = str(payload.get("candidate_strategy", "objectives"))
            if candidate_strategy not in {"objectives", "alternatives"}:
                raise ValueError("candidate_strategy 仅支持 objectives 或 alternatives")
            if selected_profile == "efficient" and candidate_strategy == "objectives":
                candidate_strategy = "alternatives"
            max_share_factor = float(payload.get("max_share_factor", 0.60))
            max_weight_factor = float(payload.get("max_weight_factor", 1.40))
            max_time_factor = float(payload.get("max_time_factor", 1.50))
            max_distance_factor = float(payload.get("max_distance_factor", 1.50))
            edge_penalty_factor = float(payload.get("edge_penalty_factor", 1.35))
            max_attempts = int(payload.get("max_attempts", 12))
            traffic_events = payload.get("traffic_events") or []
            if not isinstance(traffic_events, list):
                raise ValueError("traffic_events 必须是数组")
            traffic_level = str(options.get(
                "traffic_level", payload.get("traffic_level", "off"),
            )).lower()
            if traffic_level not in {"off", "light", "moderate", "severe"}:
                raise ValueError("traffic_level 仅支持 off/light/moderate/severe")
            traffic_seed = int(options.get(
                "traffic_seed", payload.get("traffic_seed", 20261201),
            ))
            time_step = int(options.get(
                "time_step", payload.get("time_step", 0),
            ))
            closed_edge_ids = options.get(
                "closed_edge_ids", payload.get("closed_edge_ids", []),
            ) or []
            if not isinstance(closed_edge_ids, list) or len(closed_edge_ids) > 100:
                raise ValueError("closed_edge_ids 必须是最多 100 项的数组")
            closed_edge_ids = [int(edge_id) for edge_id in closed_edge_ids]
            closure_events = [
                {"edge_id": edge_id, "closed": True} for edge_id in closed_edge_ids
            ]
            previous_edge_ids = payload.get("previous_edge_ids") or []
            previous_edge_id = payload.get("previous_edge_id")
            if reroute_request:
                if not isinstance(previous_edge_ids, list) or len(previous_edge_ids) > 100_000:
                    raise ValueError("previous_edge_ids 必须是最多 100000 项的数组")
                previous_edge_ids = [int(edge_id) for edge_id in previous_edge_ids]
                previous_edge_id = None if previous_edge_id is None else int(previous_edge_id)
                trigger = str(payload.get("trigger", "manual"))
                if trigger not in {"manual", "off_route", "traffic", "closed", "cost", "battery"}:
                    raise ValueError("不支持的重规划触发原因")

            started = time.perf_counter()
            backend = get_backend(dataset, DATASET_DB_FILES[dataset])
            if parsed.path == "/api/route":
                snap_started = time.perf_counter()
                start_id, start_distance = snap_graph_node(
                    dataset, start_coords,
                    coordinates=backend.coordinates, backend=backend,
                    avoid_highway=avoid_highway, avoid_toll=avoid_toll,
                )
                end_id, end_distance = snap_graph_node(
                    dataset, end_coords,
                    coordinates=backend.coordinates, backend=backend,
                    avoid_highway=avoid_highway, avoid_toll=avoid_toll,
                )
                snap_info = _nearest_snap_info(
                    start_id, start_distance, end_id, end_distance,
                    start_coords, end_coords, snap_started,
                )
                legacy_result = build_legacy_route_response(
                    backend, dataset, start_id, end_id,
                    start_distance, end_distance, algorithm,
                    profile=selected_profile,
                    capture_snapshots=include_snapshots,
                    request_started=started,
                    avoid_highway=avoid_highway,
                    avoid_traffic=avoid_traffic,
                    avoid_toll=avoid_toll,
                    use_observed_speed=use_observed_speed,
                    prefer_scenic=prefer_scenic,
                    prefer_charging=prefer_charging,
                    snap_info=snap_info,
                )
                self.send_json(HTTPStatus.OK, legacy_result, cache_seconds=0)
                return
            traffic_scenario = None
            if traffic_level != "off":
                scenario = get_cached_scenario(
                    backend, dataset, traffic_level, traffic_seed, time_step,
                )
                traffic_events = merge_traffic_events(
                    scenario["events"], traffic_events, closure_events,
                )
                traffic_scenario = scenario_summary(scenario)
            else:
                traffic_events = merge_traffic_events(traffic_events, closure_events)

            common_options = {
                "algorithm": algorithm,
                "route_count": route_count,
                "capture_snapshots": include_snapshots,
                "departure_time": payload.get("departure_time"),
                "traffic_slot": payload.get("traffic_slot"),
                "traffic_events": traffic_events,
                "avoid_highway": avoid_highway,
                "avoid_toll": avoid_toll,
                "avoid_traffic": avoid_traffic,
                "hard_avoid_traffic": hard_avoid_traffic,
                "use_observed_speed": use_observed_speed,
                "prefer_scenic": prefer_scenic,
                "prefer_charging": prefer_charging,
                "require_charging": require_charging,
                "vehicle_range_km": vehicle_range_km,
                "reserve_range_km": reserve_range_km,
                "vehicle": vehicle,
            }
            def plan_access_pair(start_id, end_id):
                if reroute_request:
                    return plan_reroute(
                        backend, start_id, end_id, trigger=trigger,
                        previous_edge_ids=previous_edge_ids, previous_edge_id=previous_edge_id,
                        primary_profile=selected_profile, max_time_factor=max_time_factor,
                        max_distance_factor=max_distance_factor, **common_options,
                    )
                if candidate_strategy == "objectives":
                    return plan_objective_routes(
                        backend, start_id, end_id, primary_profile=selected_profile,
                        max_time_factor=max_time_factor, max_distance_factor=max_distance_factor,
                        **common_options,
                    )
                return plan_alternative_routes(
                    backend, start_id, end_id, profile=selected_profile,
                    max_share_factor=max_share_factor, max_weight_factor=max_weight_factor,
                    edge_penalty_factor=edge_penalty_factor, max_attempts=max_attempts,
                    **common_options,
                )

            multi_result, snap_info = plan_with_nearest_snapping(
                backend, start_coords, end_coords, plan_access_pair, options=common_options,
                start_heading_deg=None if start.get("heading_deg") is None else float(start["heading_deg"]),
                end_heading_deg=None if end.get("heading_deg") is None else float(end["heading_deg"]),
            )
            start_id, end_id = snap_info["snap_start_node"], snap_info["snap_end_node"]
            start_distance = snap_info["snap_start"]["access_m"]
            end_distance = snap_info["snap_end"]["access_m"]
            candidates = multi_result["routes"]
            visible_node_ids: set[str] = set()
            selected_result = candidates[0]
            for candidate in candidates:
                visible_node_ids.update(candidate["path"])
            if include_snapshots:
                visible_node_ids.update(
                    node_id
                    for snapshot in selected_result.get("snapshots", [])
                    for node_id in snapshot["expandedDelta"] + snapshot["frontier"]
                )
            coordinate_index = backend.coordinates
            nodes = {
                node_id: {"lat": coordinate_index[node_id][0], "lon": coordinate_index[node_id][1]}
                for node_id in visible_node_ids if node_id in coordinate_index
            }
            for candidate in candidates:
                candidate["nodes"] = nodes
            response = {
                **selected_result,
                **snap_info,
                "schema_version": ROUTE_SCHEMA_VERSION,
                "service_version": SERVICE_VERSION,
                "candidates": candidates,
                "nodes": nodes,
                "start": {"id": start_id, "lat": coordinate_index[start_id][0], "lon": coordinate_index[start_id][1], "snap_distance": start_distance},
                "end": {"id": end_id, "lat": coordinate_index[end_id][0], "lon": coordinate_index[end_id][1], "snap_distance": end_distance},
                "algorithm": algorithm,
                "algorithm_used": selected_result["algorithm_used"],
                "dataset": dataset,
                "selected_profile": selected_profile,
                "traffic_data": multi_result["traffic_data_source"],
                "traffic_scenario": traffic_scenario,
                "closure_count": len(closed_edge_ids),
                "multi_route": {key: value for key, value in multi_result.items() if key != "routes"},
                "server_ms": round((time.perf_counter() - started) * 1000, 3),
                "graph_load_ms": round(backend.loaded_ms, 3),
            }
            if reroute_request:
                reroute_info = dict(multi_result.get("reroute") or {})
                reroute_info.update({
                    "from_current_position": True,
                    "previous_edge_count": len(previous_edge_ids),
                    "active_traffic_events": multi_result["active_traffic_events"],
                })
                response["reroute"] = reroute_info
            self.send_json(HTTPStatus.OK, response, cache_seconds=0)
        except NoRouteError as error:
            self.send_json(HTTPStatus.BAD_REQUEST, error_payload(
                "NO_ROUTE", error, **getattr(error, "snap_info", {}),
            ))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            self.send_json(HTTPStatus.BAD_REQUEST, error_payload("INVALID_REQUEST", error))
        except Exception as error:  # Keep a failed route request JSON-shaped for the UI.
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, error_payload("INTERNAL_ERROR", error))

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        if parsed.path == "/api/health":
            with STARTUP_LOCK:
                startup = dict(STARTUP_STATE)
            self.send_json(HTTPStatus.OK, {
                "ok": True,
                "ready": startup["status"] == "ready",
                "startup": startup,
                "service_version": SERVICE_VERSION,
                "default_dataset": "guangdong",
                "datasets": {dataset: bool(metadata) for dataset, metadata in DATASET_METADATA.items()},
            })
            return
        if parsed.path == "/api/datasets":
            self.send_json(HTTPStatus.OK, [
                {
                    "id": dataset_id,
                    "name": DATASET_NAMES[dataset_id],
                    "level": "province" if dataset_id == "guangdong" else "city" if dataset_id == "shenzhen" else "district",
                    "available": bool(DATASET_METADATA.get(dataset_id)),
                    "nodes": int(DATASET_METADATA[dataset_id].get("node_count", 0)) if DATASET_METADATA.get(dataset_id) else 0,
                    "edges": int(DATASET_METADATA[dataset_id].get("edge_count", 0)) if DATASET_METADATA.get(dataset_id) else 0,
                    "bbox": json.loads(DATASET_METADATA[dataset_id].get("bbox", "[]")) if DATASET_METADATA.get(dataset_id) else [],
                }
                for dataset_id in DATASET_NAMES
            ])
            return
        if parsed.path == "/api/v1/traffic/scenario":
            query = parse_qs(parsed.query)
            dataset = query.get("dataset", ["guangdong"])[0]
            if dataset not in DATASET_DB_FILES:
                self.send_json(HTTPStatus.BAD_REQUEST, error_payload("INVALID_REQUEST", "未知数据集"))
                return
            level = query.get("level", ["moderate"])[0].lower()
            if level not in {"off", "light", "moderate", "severe"}:
                self.send_json(HTTPStatus.BAD_REQUEST, error_payload("INVALID_REQUEST", "level 仅支持 off/light/moderate/severe"))
                return
            try:
                seed = int(query.get("seed", ["20261201"])[0])
                time_step = int(query.get("time_step", ["0"])[0])
                raw_closed = query.get("closed_edges", [""])[0].strip()
                closed_edge_ids = [
                    int(edge_id) for edge_id in raw_closed.split(",") if edge_id.strip()
                ] if raw_closed else []
            except ValueError:
                self.send_json(HTTPStatus.BAD_REQUEST, error_payload("INVALID_REQUEST", "seed/time_step/closed_edges 格式错误"))
                return
            if len(closed_edge_ids) > 100:
                self.send_json(HTTPStatus.BAD_REQUEST, error_payload("INVALID_REQUEST", "closed_edges 最多 100 条"))
                return
            with STARTUP_LOCK:
                startup = dict(STARTUP_STATE)
            if startup["status"] != "ready" and dataset == "guangdong":
                self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, error_payload(
                    "GRAPH_LOADING", startup.get("message", "路网加载中"),
                ))
                return
            started = time.perf_counter()
            try:
                backend = get_backend(dataset, DATASET_DB_FILES[dataset])
                if level == "off":
                    layer = scenario_edge_payload(backend, None, closed_edge_ids)
                    layer["scenario"] = {
                        "level": "off", "seed": seed, "time_step": time_step,
                        "event_count": 0, "factor_p50": 1.0,
                        "factor_p90": 1.0, "factor_max": 1.0,
                    }
                else:
                    scenario = get_cached_scenario(backend, dataset, level, seed, time_step)
                    layer = scenario_edge_payload(backend, scenario, closed_edge_ids)
                self.send_json(HTTPStatus.OK, {
                    **layer,
                    "schema_version": ROUTE_SCHEMA_VERSION,
                    "dataset": dataset,
                    "server_ms": round((time.perf_counter() - started) * 1000, 3),
                }, cache_seconds=60)
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, error_payload("INVALID_REQUEST", error))
            except Exception as error:
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, error_payload("INTERNAL_ERROR", error))
            return
        if parsed.path == "/api/ch/events":
            dataset = parse_qs(parsed.query).get("dataset", ["guangdong"])[0]
            try:
                self.send_json(HTTPStatus.OK, load_ch_replay(dataset), cache_seconds=300)
            except ValueError as error:
                self.send_json(HTTPStatus.NOT_FOUND, error_payload("NOT_FOUND", error))
            except Exception as error:  # Keep replay failures JSON-shaped for the UI.
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, error_payload("INTERNAL_ERROR", error))
            return
        super().do_GET()

    def log_message(self, format: str, *args) -> None:
        print(f"[server] {self.address_string()} - {format % args}")


def _warm_default_backend() -> None:
    with STARTUP_LOCK:
        STARTUP_STATE.update(status="loading", stage="loading_graph", message="正在读取广东省路网并建立内存索引…", error=None)
    started = time.perf_counter()
    try:
        get_backend("guangdong", DATASET_DB_FILES["guangdong"])
        elapsed_ms = (time.perf_counter() - started) * 1000
        with STARTUP_LOCK:
            STARTUP_STATE.update(status="ready", stage="ready", message="广东省路网已就绪", error=None)
        print(f"广东省 A4 路网已预加载：{elapsed_ms:.1f} ms")
    except Exception as error:
        with STARTUP_LOCK:
            STARTUP_STATE.update(status="failed", stage="failed", message="路网加载失败，可点击重试", error=f"{type(error).__name__}: {error}")
        print(f"广东省 A4 路网预加载失败：{error}")


def _start_backend_warmup() -> bool:
    global STARTUP_THREAD
    with STARTUP_LOCK:
        if STARTUP_STATE["status"] == "loading":
            return False
        STARTUP_STATE.update(status="loading", stage="loading_graph", message="正在读取广东省路网并建立内存索引…", error=None)
        STARTUP_THREAD = threading.Thread(target=_warm_default_backend, name="g4-road-index", daemon=True)
        thread = STARTUP_THREAD
    thread.start()
    return True


def main() -> None:
    print(f"G4 导航服务器：http://localhost:{PORT}/")
    print("A4 导航默认使用广东省 SQLite 路网；路线由后端计算后返回搜索轨迹和最终路径。")
    for dataset, metadata in DATASET_METADATA.items():
        if metadata:
            print(f"{DATASET_NAMES[dataset]} SQLite 路网：{DATASET_DB_FILES[dataset]} · {metadata.get('edge_count', '?')} 条有向边")
    server = None
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
        _start_backend_warmup()
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务器已停止")
    finally:
        if server is not None:
            server.server_close()
        close_backends()


if __name__ == "__main__":
    main()
