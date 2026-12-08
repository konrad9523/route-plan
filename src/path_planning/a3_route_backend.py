"""A3 C++ single-route backends used by the A4 navigation service."""

from __future__ import annotations

import ctypes as ct
import hashlib
import json
import math
import os
import sqlite3
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from pathlib import Path

import numpy as np

from .route_cost_model import (
    CONGESTED_STATUSES, HIGHWAY_TYPES, ROUTE_PROFILES,
    build_cost_weights, build_edge_mask,
)


ROOT = Path(os.environ.get("G4_DESKTOP_ROOT", Path(__file__).resolve().parents[2]))
DATA_ROOT = Path(os.environ.get("G4_DATA_ROOT", ROOT / "data"))
A3_ROOT = ROOT / "a3-runtime" / "workspaces" / "A3_性能"
A2_ROOT = ROOT / "a3-runtime" / "workspaces" / "A2_算法"
BUILD_DIR = ROOT / ".a3-route-build"
LOCK = threading.RLock()
BACKENDS: dict[str, "A3RouteBackend"] = {}
ROUTABLE_HIGHWAYS = (
    "motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
    "secondary", "secondary_link", "tertiary", "tertiary_link",
)


def _parse_linestring_geometry(value: object) -> list[dict[str, float]]:
    """Return WGS84 points from the edge WKT in frontend-friendly form."""
    text = str(value or "").strip()
    if not text:
        return []
    # The current G4 SQLite export stores geometry as JSON [[lon, lat], ...],
    # while newer A2 exports use WKT. Accept both explicit formats without
    # changing either database format.
    if text.startswith("["):
        try:
            value = json.loads(text)
            return [
                {"lat": float(point[1]), "lon": float(point[0])}
                for point in value
                if isinstance(point, (list, tuple)) and len(point) >= 2
            ]
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    if "EMPTY" in text.upper() or "(" not in text or ")" not in text:
        return []
    body = text[text.find("(") + 1:text.rfind(")")]
    points: list[dict[str, float]] = []
    for item in body.split(","):
        parts = item.strip(" ()").split()
        if len(parts) < 2:
            continue
        try:
            lon, lat = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        points.append({"lat": lat, "lon": lon})
    return points

I64_P = ct.POINTER(ct.c_int64)
U64_P = ct.POINTER(ct.c_uint64)
DOUBLE_P = ct.POINTER(ct.c_double)

SOURCES = {
    "dijkstra": (A3_ROOT / "01_Dijkstra" / "cpp" / "dijkstra_cpp.cpp",),
    "astar": (A3_ROOT / "03_Astar" / "cpp" / "astar_cpp.cpp",),
    "ch": (
        A3_ROOT / "05_CH" / "cpp" / "ch_c_api.cpp",
        A3_ROOT / "05_CH" / "cpp" / "ch.cpp",
        A2_ROOT / "algorithms.hpp",
        A2_ROOT / "graph_types.hpp",
    ),
    "bidirectional_astar": (
        A3_ROOT / "04_双向Astar" / "cpp" / "a4_bidirectional_astar_c_api.cpp",
        A3_ROOT / "04_双向Astar" / "cpp" / "bidirectional_astar_variants.cpp",
        A3_ROOT / "04_双向Astar" / "cpp" / "bidirectional_astar_variants.hpp",
        A3_ROOT / "04_双向Astar" / "cpp" / "bidirectional_astar_received.cpp",
        A2_ROOT / "algorithms.hpp",
        A2_ROOT / "graph_types.hpp",
    ),
}
DLLS = {
    name: BUILD_DIR / f"{name}_cpp.dll"
    for name in SOURCES
}


def _native_path(path: Path) -> str:
    """Pass a UTF-8 path to the CH C ABI."""
    return str(path)


def _compile_dll(name: str) -> Path:
    target = DLLS[name]
    sources = SOURCES[name]
    # The CH C ABI is shipped as a prebuilt runtime asset. Its source tree
    # may be newer than the copied DLL after packaging, but the runtime must
    # still be able to load the verified asset and its prepared cache.
    if name == "ch" and target.is_file():
        return target
    if target.is_file() and all(target.stat().st_mtime_ns >= source.stat().st_mtime_ns for source in sources):
        return target
    raise RuntimeError(f"A3 C++ {name} DLL 不存在或已过期：{target}；请先重新构建桌面包")


def _configure_dijkstra(library) -> None:
    library.dijkstra_graph_create.argtypes = [ct.c_int64, ct.c_int64, I64_P, I64_P, DOUBLE_P, I64_P, ct.POINTER(ct.c_int32)]
    library.dijkstra_graph_create.restype = ct.c_void_p
    library.dijkstra_graph_destroy.argtypes = [ct.c_void_p]
    library.dijkstra_graph_destroy.restype = None
    library.dijkstra_run.argtypes = [
        ct.c_void_p, ct.c_int32, ct.c_int64, ct.c_int64, I64_P, ct.c_int64,
        I64_P, ct.c_int64, ct.POINTER(ct.c_int64), ct.POINTER(ct.c_int64),
        DOUBLE_P, U64_P, U64_P, I64_P, ct.c_int64, ct.POINTER(ct.c_int64),
    ]
    library.dijkstra_run.restype = ct.c_int32


def _configure_astar(library) -> None:
    library.astar_graph_create.argtypes = [ct.c_int64, ct.c_int64, I64_P, I64_P, DOUBLE_P, I64_P, DOUBLE_P, DOUBLE_P, ct.POINTER(ct.c_int32)]
    library.astar_graph_create.restype = ct.c_void_p
    library.astar_graph_destroy.argtypes = [ct.c_void_p]
    library.astar_graph_destroy.restype = None
    library.astar_graph_update_weights.argtypes = [ct.c_void_p, DOUBLE_P, ct.c_int64, U64_P]
    library.astar_graph_update_weights.restype = ct.c_int32
    library.astar_prepare_geometry.argtypes = [ct.c_void_p, DOUBLE_P, DOUBLE_P, U64_P]
    library.astar_prepare_geometry.restype = ct.c_int32
    library.astar_prepare_reverse.argtypes = [ct.c_void_p, U64_P]
    library.astar_prepare_reverse.restype = ct.c_int32
    library.astar_run.argtypes = [
        ct.c_void_p, ct.c_int32, ct.c_int32, ct.c_int32, ct.c_int64, ct.c_int64,
        I64_P, ct.c_int64, I64_P, ct.c_int64, ct.POINTER(ct.c_int64),
        ct.POINTER(ct.c_int64), DOUBLE_P, U64_P, U64_P, U64_P, U64_P, U64_P,
        I64_P, ct.c_int64, ct.POINTER(ct.c_int64),
    ]
    library.astar_run.restype = ct.c_int32


def _configure_ch(library) -> None:
    library.ch_graph_create_cached.argtypes = [
        ct.c_int64, ct.c_int64, I64_P, I64_P, DOUBLE_P, I64_P,
        ct.c_char_p, ct.c_char_p, ct.POINTER(ct.c_int32), U64_P, U64_P,
        ct.POINTER(ct.c_int32), ct.POINTER(ct.c_int64), ct.POINTER(ct.c_int64),
    ]
    library.ch_graph_create_cached.restype = ct.c_void_p
    library.ch_last_error.argtypes = []
    library.ch_last_error.restype = ct.c_char_p
    library.ch_graph_destroy.argtypes = [ct.c_void_p]
    library.ch_graph_destroy.restype = None
    library.ch_run.argtypes = [
        ct.c_void_p, ct.c_int64, ct.c_int64, I64_P, ct.c_int64, I64_P,
        ct.c_int64, ct.POINTER(ct.c_int64), ct.POINTER(ct.c_int64), DOUBLE_P,
        U64_P, U64_P, U64_P, I64_P, ct.c_int64, ct.POINTER(ct.c_int64),
    ]
    library.ch_run.restype = ct.c_int32


def _configure_bidirectional_astar(library) -> None:
    library.bidirectional_astar_graph_create.argtypes = [
        ct.c_int64, ct.c_int64, I64_P, I64_P, DOUBLE_P, I64_P,
        DOUBLE_P, DOUBLE_P, ct.POINTER(ct.c_int32), U64_P,
        ct.POINTER(ct.c_int64),
    ]
    library.bidirectional_astar_graph_create.restype = ct.c_void_p
    library.bidirectional_astar_graph_destroy.argtypes = [ct.c_void_p]
    library.bidirectional_astar_graph_destroy.restype = None
    library.bidirectional_astar_run.argtypes = [
        ct.c_void_p, ct.c_int64, ct.c_int64,
        I64_P, ct.c_int64, I64_P, ct.c_int64,
        ct.POINTER(ct.c_int64), ct.POINTER(ct.c_int64), DOUBLE_P,
        U64_P, U64_P, U64_P, U64_P, U64_P,
        I64_P, ct.c_int64, ct.POINTER(ct.c_int64),
    ]
    library.bidirectional_astar_run.restype = ct.c_int32


NATIVE_LIBRARIES: dict[str, object] = {}


def _native_library(algorithm: str):
    """Load and configure each native DLL once for the process lifetime."""
    with LOCK:
        cached = NATIVE_LIBRARIES.get(algorithm)
        if cached is not None:
            return cached
        library = ct.CDLL(str(_compile_dll(algorithm)))
        configure = {
            "dijkstra": _configure_dijkstra,
            "astar": _configure_astar,
            "ch": _configure_ch,
            "bidirectional_astar": _configure_bidirectional_astar,
        }[algorithm]
        configure(library)
        NATIVE_LIBRARIES[algorithm] = library
        return library


class _CoordinateView(Mapping[str, tuple[float, float]]):
    """Dictionary-compatible node coordinates backed by existing graph arrays."""

    def __init__(self, node_index: dict[str, int], lats: np.ndarray, lons: np.ndarray):
        self._node_index = node_index
        self._lats = lats
        self._lons = lons

    def __getitem__(self, node_id: str) -> tuple[float, float]:
        index = self._node_index[str(node_id)]
        return float(self._lats[index]), float(self._lons[index])

    def __iter__(self) -> Iterator[str]:
        return iter(self._node_index)

    def __len__(self) -> int:
        return len(self._node_index)


class _GraphProfile:
    def __init__(self, key: str, objective: str, indptr: np.ndarray,
                 indices: np.ndarray, weights: np.ndarray,
                 edge_ids: np.ndarray, edge_sources: np.ndarray,
                 cache_key: str):
        self.key = key
        self.objective = objective
        self.indptr = indptr
        self.indices = indices
        self.weights = weights
        self.edge_ids = edge_ids
        self.edge_sources = edge_sources
        self.edge_count = len(edge_ids)
        self.cache_key = cache_key
        self.handles: dict[str, tuple[object, object]] = {}
        self.preprocess_ms: dict[str, float] = {}
        self.cache_load_ms: dict[str, float] = {}

    def arrays(self):
        return (
            self.indptr.ctypes.data_as(I64_P),
            self.indices.ctypes.data_as(I64_P),
            self.weights.ctypes.data_as(DOUBLE_P),
            self.edge_ids.ctypes.data_as(I64_P),
        )


class A3RouteBackend:
    """One SQLite graph with cached weighted views and lazy C++ handles."""

    def __init__(self, dataset: str, database: Path):
        self.dataset = dataset
        self.database = database
        self.node_ids: list[str] = []
        self.node_index: dict[str, int] = {}
        self.coordinates: Mapping[str, tuple[float, float]]
        self.indptr: np.ndarray
        self.indices: np.ndarray
        self.weights: np.ndarray
        self.edge_ids: np.ndarray
        self.edge_sources: np.ndarray
        self.lons: np.ndarray
        self.lats: np.ndarray
        self.distances_m: np.ndarray
        self.travel_times_s: np.ndarray
        self.signal_wait_s: np.ndarray
        self.signal_counts: np.ndarray
        self.speed_kph: np.ndarray
        self.elevation_gain_m: np.ndarray
        self.elevation_loss_m: np.ndarray
        self.elevation_quality_ok: np.ndarray
        self.scenic_counts: np.ndarray
        self.charging_counts: np.ndarray
        self.observed_speed_kph: np.ndarray
        self.observed_speed_points: np.ndarray
        self.observed_congested: np.ndarray
        self.highway_forbidden: np.ndarray
        self.toll_forbidden: np.ndarray
        self.edge_position_by_id: dict[int, int] = {}
        self._slot_speed_cache: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        # Route candidates from the same request overlap heavily.  Keep a
        # bounded LRU of immutable database edge details so multi-weight
        # selection does not repeatedly parse the same WKT and POI links.
        self._edge_detail_cache: OrderedDict[int, dict] = OrderedDict()
        self._edge_detail_cache_limit = 10_000
        self._edge_detail_metadata_ready = False
        self._edge_detail_selected_columns: tuple[str, ...] = ()
        self._edge_detail_edge_key = "edge_order"
        self._edge_detail_has_effective_signals = False
        self._edge_detail_scenic_link_source: str | None = None
        self.profiles: OrderedDict[str, _GraphProfile] = OrderedDict()
        self._request_profile: _GraphProfile | None = None
        self.profile_limit = 3
        self.loaded_ms = 0.0
        self.query_lock = threading.RLock()
        self._load_graph()

    def _load_graph(self) -> None:
        started = time.perf_counter()
        with sqlite3.connect(self.database) as connection:
            all_node_rows = connection.execute("SELECT node_id, lon, lat FROM nodes ORDER BY rowid").fetchall()
            columns = {row[1] for row in connection.execute("PRAGMA table_info(edges)")}
            source_column = "source" if "source" in columns else "from_node"
            target_column = "target" if "target" in columns else "to_node"
            edge_order = "edge_order" if "edge_order" in columns else "CAST(edge_id AS INTEGER)"
            highway_marks = ",".join("?" for _ in ROUTABLE_HIGHWAYS)
            optional_columns = (
                "v3_base_travel_time_s_est",
                "v3_signal_wait_s_candidate_est",
                "v3_signal_count_candidate",
                "v3_scenic_unique_count_candidate",
                "v3_scenic_core_count_candidate",
                "v3_scenic_extra_count_candidate",
                "scenic_count_amap",
                "v3_car_charging_count_candidate",
                "charging_count_amap",
                "observed_speed_kmh",
                "observed_speed_pts",
                "observed_speed_status",
                "elevation_gain_m",
                "toll",
                "elevation_loss_m",
                "grade_flagged",
                "gain_flagged",
            )
            # A2's enhanced SQLite schema adds the v3/terrain/traffic columns.
            # The existing G4 database predates those columns, so select NULL
            # aliases for only the missing optional fields. This keeps the row
            # contract below explicit and prevents a schema mismatch from
            # blocking the basic route planner.
            optional_select = ", ".join(
                column if column in columns else f"NULL AS {column}"
                for column in optional_columns
            )
            edge_data = list(connection.execute(
                f"SELECT {edge_order}, edge_id, {source_column}, {target_column}, "
                f"length_m, highway, name, speed_kph, {optional_select} "
                "FROM edges "
                f"WHERE highway IN ({highway_marks}) ORDER BY {edge_order}",
                ROUTABLE_HIGHWAYS,
            ))
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            effective_signals = (
                {int(edge_id): (int(count), float(wait)) for edge_id, count, wait in connection.execute(
                    "SELECT edge_order,signal_count,legacy_wait_s FROM a1_edge_signal_effective"
                )} if "a1_edge_signal_effective" in tables else {}
            )
            filtered_chargers = (
                {int(edge_id): int(count) for edge_id, count in connection.execute(
                    "SELECT edge_order,COUNT(DISTINCT poi_id) FROM a1_poi_edge_links "
                    "WHERE poi_kind='charging' AND is_filtered_car_charging=1 GROUP BY edge_order"
                )} if "a1_poi_edge_links" in tables else None
            )
        # SQLite also keeps disconnected OSM nodes. They cannot be selected by
        # edge snapping and only make the native indexes larger, so compact the
        # runtime graph to nodes that occur in at least one directed edge.
        active_ids = {str(row[2]) for row in edge_data} | {str(row[3]) for row in edge_data}
        node_rows = [row for row in all_node_rows if str(row[0]) in active_ids]
        self.node_ids = [str(row[0]) for row in node_rows]
        self.node_index = {node_id: index for index, node_id in enumerate(self.node_ids)}
        self.lons = np.ascontiguousarray([float(row[1]) for row in node_rows], dtype=np.float64)
        self.lats = np.ascontiguousarray([float(row[2]) for row in node_rows], dtype=np.float64)
        self.coordinates = _CoordinateView(self.node_index, self.lats, self.lons)

        node_count, edge_count = len(self.node_ids), len(edge_data)
        counts = np.zeros(node_count, dtype=np.int64)
        source_indices = np.empty(edge_count, dtype=np.int64)
        target_indices = np.empty(edge_count, dtype=np.int64)
        distances = np.empty(edge_count, dtype=np.float64)
        travel_times = np.empty(edge_count, dtype=np.float64)
        signal_waits = np.empty(edge_count, dtype=np.float64)
        signal_counts = np.empty(edge_count, dtype=np.float64)
        speeds = np.empty(edge_count, dtype=np.float64)
        elevation_gains = np.empty(edge_count, dtype=np.float64)
        elevation_losses = np.empty(edge_count, dtype=np.float64)
        elevation_quality = np.empty(edge_count, dtype=np.bool_)
        scenic_counts = np.empty(edge_count, dtype=np.float64)
        charging_counts = np.empty(edge_count, dtype=np.float64)
        observed_speeds = np.empty(edge_count, dtype=np.float64)
        observed_points = np.empty(edge_count, dtype=np.int64)
        observed_congested = np.empty(edge_count, dtype=np.bool_)
        highway_forbidden = np.empty(edge_count, dtype=np.bool_)
        toll_forbidden = np.empty(edge_count, dtype=np.bool_)
        edge_ids = np.empty(edge_count, dtype=np.int64)
        for row_index, row in enumerate(edge_data):
            (edge_id, _osm_edge_id, source, target, length, highway, _name,
             speed, travel_time, signal_wait, signal_count, scenic_count,
             scenic_core, scenic_extra, scenic_amap,
             charging_count, charging_amap,
             observed_speed, observed_count, status, elevation_gain, toll,
             elevation_loss, grade_flagged, gain_flagged) = row
            source_index = self.node_index[str(source)]
            target_index = self.node_index[str(target)]
            source_indices[row_index] = source_index
            target_indices[row_index] = target_index
            distance = max(0.001, float(length or 0.0))
            speed_value = max(5.0, float(speed or 0.0))
            time_value = float(travel_time or 0.0)
            if time_value <= 0.0:
                time_value = distance * 3.6 / speed_value
            distances[row_index] = distance
            travel_times[row_index] = max(0.001, time_value)
            effective = effective_signals.get(int(edge_id))
            signal_waits[row_index] = max(0.0, effective[1] if effective else float(signal_wait or 0.0))
            signal_counts[row_index] = max(0.0, effective[0] if effective else float(signal_count or 0.0))
            speeds[row_index] = speed_value
            elevation_gains[row_index] = max(0.0, float(elevation_gain or 0.0))
            elevation_losses[row_index] = max(0.0, float(elevation_loss or 0.0))
            elevation_quality[row_index] = not bool(grade_flagged or gain_flagged)
            scenic_value = max(
                float(scenic_count or 0.0),
                float(scenic_core or 0.0) + 0.5 * float(scenic_extra or 0.0),
                float(scenic_amap or 0.0),
            )
            scenic_counts[row_index] = max(0.0, scenic_value)
            charging_value = max(
                float(charging_count or 0.0),
                float(charging_amap or 0.0),
                float(filtered_chargers.get(int(edge_id), 0) if filtered_chargers is not None else 0.0),
            )
            charging_counts[row_index] = max(0.0, charging_value)
            observed_speeds[row_index] = max(0.0, float(observed_speed or 0.0))
            observed_points[row_index] = max(0, int(observed_count or 0))
            observed_congested[row_index] = str(status or "").strip() in CONGESTED_STATUSES
            highway_forbidden[row_index] = str(highway or "") in HIGHWAY_TYPES
            toll_forbidden[row_index] = str(toll or "").strip().lower() in {"yes", "true", "1"}
            edge_ids[row_index] = int(edge_id)
            counts[source_index] += 1
        self.indptr = np.empty(node_count + 1, dtype=np.int64)
        self.indptr[0] = 0
        np.cumsum(counts, out=self.indptr[1:])
        cursor = self.indptr[:-1].copy()
        self.indices = np.empty(edge_count, dtype=np.int64)
        self.weights = np.empty(edge_count, dtype=np.float64)
        self.edge_ids = np.empty(edge_count, dtype=np.int64)
        self.edge_sources = np.empty(edge_count, dtype=np.int64)
        self.distances_m = np.empty(edge_count, dtype=np.float64)
        self.travel_times_s = np.empty(edge_count, dtype=np.float64)
        self.signal_wait_s = np.empty(edge_count, dtype=np.float64)
        self.signal_counts = np.empty(edge_count, dtype=np.float64)
        self.speed_kph = np.empty(edge_count, dtype=np.float64)
        self.elevation_gain_m = np.empty(edge_count, dtype=np.float64)
        self.elevation_loss_m = np.empty(edge_count, dtype=np.float64)
        self.elevation_quality_ok = np.empty(edge_count, dtype=np.bool_)
        self.scenic_counts = np.empty(edge_count, dtype=np.float64)
        self.charging_counts = np.empty(edge_count, dtype=np.float64)
        self.observed_speed_kph = np.empty(edge_count, dtype=np.float64)
        self.observed_speed_points = np.empty(edge_count, dtype=np.int64)
        self.observed_congested = np.empty(edge_count, dtype=np.bool_)
        self.highway_forbidden = np.empty(edge_count, dtype=np.bool_)
        self.toll_forbidden = np.empty(edge_count, dtype=np.bool_)
        for row_index in range(edge_count):
            position = cursor[source_indices[row_index]]
            self.indices[position] = target_indices[row_index]
            self.weights[position] = distances[row_index]
            self.edge_ids[position] = edge_ids[row_index]
            self.edge_sources[position] = source_indices[row_index]
            self.distances_m[position] = distances[row_index]
            self.travel_times_s[position] = travel_times[row_index]
            self.signal_wait_s[position] = signal_waits[row_index]
            self.signal_counts[position] = signal_counts[row_index]
            self.speed_kph[position] = speeds[row_index]
            self.elevation_gain_m[position] = elevation_gains[row_index]
            self.elevation_loss_m[position] = elevation_losses[row_index]
            self.elevation_quality_ok[position] = elevation_quality[row_index]
            self.scenic_counts[position] = scenic_counts[row_index]
            self.charging_counts[position] = charging_counts[row_index]
            self.observed_speed_kph[position] = observed_speeds[row_index]
            self.observed_speed_points[position] = observed_points[row_index]
            self.observed_congested[position] = observed_congested[row_index]
            self.highway_forbidden[position] = highway_forbidden[row_index]
            self.toll_forbidden[position] = toll_forbidden[row_index]
            cursor[source_indices[row_index]] += 1
        self.edge_position_by_id = {
            int(edge_id): position for position, edge_id in enumerate(self.edge_ids.tolist())
        }
        self.loaded_ms = (time.perf_counter() - started) * 1000

    def slot_speeds(self, slot_label: str) -> tuple[np.ndarray, np.ndarray]:
        """A1's explicitly selected speed snapshot, aligned with request graph edges."""
        cached = self._slot_speed_cache.get(slot_label)
        if cached is not None:
            return cached
        speeds = np.zeros(len(self.edge_ids), dtype=np.float64)
        points = np.zeros(len(self.edge_ids), dtype=np.int64)
        with sqlite3.connect(self.database) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "a1_speed_edge_slot_selected" not in tables:
                raise ValueError("当前路网没有 A1 分时速度数据")
            labels = {row[0] for row in connection.execute("SELECT DISTINCT slot_label FROM a1_speed_edge_slot_selected")}
            if slot_label not in labels:
                raise ValueError(f"未知交通时段 {slot_label}；可用时段：{', '.join(sorted(labels))}")
            for edge_id, speed, count in connection.execute(
                "SELECT edge_order,speed_kmh,qualified_observation_count "
                "FROM a1_speed_edge_slot_selected WHERE slot_label=? AND quality_status='accepted'",
                (slot_label,),
            ):
                position = self.edge_position_by_id.get(int(edge_id))
                if position is not None and speed and speed > 0:
                    speeds[position] = float(speed)
                    points[position] = max(1, int(count or 0))
        self._slot_speed_cache[slot_label] = (speeds, points)
        return speeds, points

    def _get_profile(
        self, objective: str, *, avoid_highway: bool = False,
        avoid_traffic: bool = False, avoid_toll: bool = False,
        use_observed_speed: bool = False,
        prefer_scenic: bool = False, prefer_charging: bool = False,
    ) -> _GraphProfile:
        key = json.dumps(
            [objective, avoid_highway, avoid_traffic, avoid_toll, use_observed_speed,
             prefer_scenic, prefer_charging], separators=(",", ":")
        )
        cached = self.profiles.get(key)
        if cached is not None:
            self.profiles.move_to_end(key)
            return cached
        weights = build_cost_weights(
            objective, distance_m=self.distances_m,
            travel_time_s=self.travel_times_s, signal_wait_s=self.signal_wait_s,
            speed_kph=self.speed_kph, elevation_gain_m=self.elevation_gain_m,
            elevation_loss_m=self.elevation_loss_m,
            elevation_quality_ok=self.elevation_quality_ok,
            scenic_count=self.scenic_counts, charging_count=self.charging_counts,
            observed_speed_kph=self.observed_speed_kph,
            observed_speed_points=self.observed_speed_points,
            use_observed_speed=use_observed_speed,
            prefer_scenic=prefer_scenic, prefer_charging=prefer_charging,
            signal_count=self.signal_counts,
        )
        allowed = build_edge_mask(
            self.highway_forbidden, self.observed_congested,
            avoid_highway=avoid_highway, avoid_traffic=avoid_traffic,
            toll_forbidden=self.toll_forbidden, avoid_toll=avoid_toll,
        )
        if bool(np.all(allowed)):
            indptr, indices, edge_ids, edge_sources = (
                self.indptr, self.indices, self.edge_ids, self.edge_sources
            )
            selected_weights = weights
        else:
            selected_indices = np.flatnonzero(allowed)
            edge_sources = np.ascontiguousarray(self.edge_sources[selected_indices])
            counts = np.bincount(edge_sources, minlength=len(self.node_ids)).astype(np.int64)
            indptr = np.empty(len(self.node_ids) + 1, dtype=np.int64)
            indptr[0] = 0
            np.cumsum(counts, out=indptr[1:])
            indices = np.ascontiguousarray(self.indices[selected_indices])
            edge_ids = np.ascontiguousarray(self.edge_ids[selected_indices])
            selected_weights = np.ascontiguousarray(weights[selected_indices])
        base_distance = (
            objective == "shortest" and not avoid_highway and not avoid_traffic
            and not avoid_toll
            and not use_observed_speed and not prefer_scenic and not prefer_charging
        )
        profile = _GraphProfile(
            key, objective, indptr, indices, selected_weights, edge_ids,
            edge_sources, "base-distance" if base_distance else key,
        )
        self.profiles[key] = profile
        while len(self.profiles) > self.profile_limit:
            _, evicted = self.profiles.popitem(last=False)
            self._close_profile(evicted)
        return profile

    @staticmethod
    def _close_profile(profile: _GraphProfile) -> None:
        destroyers = {
            "dijkstra": "dijkstra_graph_destroy",
            "bidirectional_dijkstra": "dijkstra_graph_destroy",
            "astar": "astar_graph_destroy",
            "bidirectional_astar": "bidirectional_astar_graph_destroy",
            "ch": "ch_graph_destroy",
        }
        for algorithm, (library, handle) in profile.handles.items():
            getattr(library, destroyers[algorithm])(handle)
        profile.handles.clear()

    def _init_dijkstra(self, profile: _GraphProfile, bidirectional: bool = False):
        algorithm = "bidirectional_dijkstra" if bidirectional else "dijkstra"
        if algorithm in profile.handles:
            return profile.handles[algorithm]
        library = _native_library("dijkstra")
        error = ct.c_int32()
        handle = library.dijkstra_graph_create(
            len(self.node_ids), profile.edge_count, *profile.arrays(), ct.byref(error)
        )
        if not handle or error.value != 0:
            raise RuntimeError(f"A3 C++ Dijkstra 图初始化失败：状态码 {error.value}")
        profile.handles[algorithm] = (library, handle)
        return library, handle

    def _init_astar(self, profile: _GraphProfile):
        if "astar" in profile.handles:
            return profile.handles["astar"]
        library = _native_library("astar")
        error = ct.c_int32()
        handle = library.astar_graph_create(
            len(self.node_ids), profile.edge_count, *profile.arrays(),
            self.lons.ctypes.data_as(DOUBLE_P), self.lats.ctypes.data_as(DOUBLE_P), ct.byref(error)
        )
        if not handle or error.value != 0:
            raise RuntimeError(f"A3 C++ A* 图初始化失败：状态码 {error.value}")
        prepared = ct.c_uint64()
        hscale, pscale = ct.c_double(), ct.c_double()
        for function, args in (
            (library.astar_prepare_geometry, (handle, ct.byref(hscale), ct.byref(pscale), ct.byref(prepared))),
            (library.astar_prepare_reverse, (handle, ct.byref(prepared))),
        ):
            if function(*args) != 0:
                raise RuntimeError("A3 C++ A* 预处理失败")
        profile.preprocess_ms["astar"] = prepared.value / 1_000_000
        profile.handles["astar"] = (library, handle)
        return library, handle

    def _update_astar_weights(self, profile: _GraphProfile, weights: np.ndarray) -> float:
        updated = np.ascontiguousarray(weights, dtype=np.float64)
        if updated.shape != profile.weights.shape:
            raise ValueError("请求边权数量与路网边数不一致")
        if np.any(~np.isfinite(updated)) or np.any(updated < 0):
            raise ValueError("请求边权必须是有限非负数")
        if "astar" not in profile.handles:
            profile.weights = updated
            self._init_astar(profile)
            return profile.preprocess_ms.get("astar", 0.0)
        library, handle = profile.handles["astar"]
        elapsed = ct.c_uint64()
        status = library.astar_graph_update_weights(
            handle, updated.ctypes.data_as(DOUBLE_P), len(updated), ct.byref(elapsed)
        )
        if status != 0:
            raise RuntimeError(f"A3 C++ A* 更新请求边权失败：状态码 {status}")
        profile.weights = updated
        return elapsed.value / 1_000_000

    def _init_ch(self, profile: _GraphProfile):
        if profile.cache_key != "base-distance":
            raise ValueError("CH 缓存按路段距离构建，只支持最短路线且不能叠加偏好")
        if "ch" in profile.handles:
            return profile.handles["ch"]
        library = _native_library("ch")
        stat = self.database.stat()
        # The same SQLite dataset is copied into the portable desktop package,
        # so its absolute path and copy timestamp must not affect cache hits.
        # Node/edge counts are also stored in the binary cache and checked by
        # the C++ loader.
        cache_key = hashlib.sha256(
            f"a4-ch-v2:{self.dataset}:{stat.st_size}:{len(self.node_ids)}:{profile.edge_count}".encode()
        ).hexdigest()
        # The CH C API accepts char* and constructs std::filesystem::path from
        # it. Keep this cache filename ASCII so Windows code-page conversion
        # cannot fail when the project itself lives under a Chinese path.
        # The shipped legacy DLL receives a narrow char* path. Keep its
        # runtime cache in an ASCII temp directory so Chinese project paths
        # cannot break cache loading on Windows.
        cache_root = Path(os.environ.get("G4_CH_CACHE_DIR", os.environ.get("TEMP", "."))) / "G4RouteCache"
        cache_filename = f"g4-{self.dataset}-ch-{cache_key[:16]}.cache"
        cache_path = cache_root / cache_filename
        if not cache_path.is_file() and os.environ.get("G4_CH_BUILD") != "1":
            packaged_candidates = (
                DATA_ROOT / "ch-cache" / cache_filename,
                ROOT / "desktop-release" / "data" / "ch-cache" / cache_filename,
            )
            packaged_cache = next((path for path in packaged_candidates if path.is_file()), None)
            if packaged_cache:
                cache_root.mkdir(parents=True, exist_ok=True)
                if not cache_path.is_file() or cache_path.stat().st_size != packaged_cache.stat().st_size:
                    shutil.copy2(packaged_cache, cache_path)
        if not cache_path.is_file() and os.environ.get("G4_CH_BUILD") != "1":
            raise RuntimeError("CH 缓存未生成；请先执行离线 CH 预处理（G4_CH_BUILD=1），网页请求不会现场构建大型索引")
        error = ct.c_int32()
        preprocess_ns, cache_load_ns = ct.c_uint64(), ct.c_uint64()
        cache_hit = ct.c_int32()
        hierarchy_arcs, shortcuts = ct.c_int64(), ct.c_int64()
        handle = library.ch_graph_create_cached(
            len(self.node_ids), profile.edge_count, *profile.arrays(), _native_path(cache_path).encode(), cache_key.encode(),
            ct.byref(error), ct.byref(preprocess_ns), ct.byref(cache_load_ns), ct.byref(cache_hit),
            ct.byref(hierarchy_arcs), ct.byref(shortcuts),
        )
        if not handle or error.value != 0:
            detail = library.ch_last_error().decode("utf-8", errors="replace")
            raise RuntimeError(f"A3 C++ CH 初始化失败：状态码 {error.value} {detail}")
        profile.preprocess_ms["ch"] = preprocess_ns.value / 1_000_000
        profile.cache_load_ms["ch"] = cache_load_ns.value / 1_000_000
        profile.handles["ch"] = (library, handle)
        return library, handle

    def _init_bidirectional_astar(self, profile: _GraphProfile):
        if "bidirectional_astar" in profile.handles:
            return profile.handles["bidirectional_astar"]
        library = _native_library("bidirectional_astar")
        error = ct.c_int32()
        preprocess_ns = ct.c_uint64()
        landmark_count = ct.c_int64()
        handle = library.bidirectional_astar_graph_create(
            len(self.node_ids), profile.edge_count, *profile.arrays(),
            self.lons.ctypes.data_as(DOUBLE_P), self.lats.ctypes.data_as(DOUBLE_P),
            ct.byref(error), ct.byref(preprocess_ns), ct.byref(landmark_count),
        )
        if not handle or error.value != 0:
            raise RuntimeError(f"A3 C++ 优化双向 A* 初始化失败：状态码 {error.value}")
        profile.preprocess_ms["bidirectional_astar"] = preprocess_ns.value / 1_000_000
        profile.handles["bidirectional_astar"] = (library, handle)
        return library, handle

    def _edge_details(self, edge_ids: list[int]) -> list[dict]:
        if not edge_ids:
            return []
        requested = list(dict.fromkeys(int(edge_id) for edge_id in edge_ids))
        result: dict[int, dict] = {}
        missing: list[int] = []
        for edge_id in requested:
            cached = self._edge_detail_cache.get(edge_id)
            if cached is None:
                missing.append(edge_id)
            else:
                self._edge_detail_cache.move_to_end(edge_id)
                result[edge_id] = cached
        if not missing:
            return [result[int(edge_id)] for edge_id in edge_ids]
        columns = {
            "edge_order", "edge_id", "length_m", "highway", "name",
            "geometry_wkt", "geometry", "elevation_start_m", "elevation_end_m", "grade_pct",
            "elevation_gain_m", "elevation_loss_m", "max_gradient_pct",
            "grade_flagged", "gain_flagged",
            "v3_base_travel_time_s_est", "v3_signal_wait_s_candidate_est",
            "v3_signal_count_candidate", "v3_scenic_unique_count_candidate",
            "v3_scenic_core_count_candidate", "v3_scenic_extra_count_candidate",
            "v3_scenic_poi_ids_json", "scenic_count_amap", "scenic_nearest_m",
            "v3_car_charging_count_candidate", "v3_car_charging_poi_ids_json",
            "charging_count_amap", "charging_nearest_m",
            "observed_speed_kmh",
            "observed_speed_pts", "observed_speed_status", "toll",
        }
        with sqlite3.connect(self.database) as connection:
            if not self._edge_detail_metadata_ready:
                available = {row[1] for row in connection.execute("PRAGMA table_info(edges)")}
                tables = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self._edge_detail_selected_columns = tuple(
                    name for name in columns if name in available
                )
                self._edge_detail_edge_key = (
                    "edge_order" if "edge_order" in available else "edge_id"
                )
                self._edge_detail_has_effective_signals = (
                    "a1_edge_signal_effective" in tables
                )
                if "scenic_edge_links" in tables:
                    self._edge_detail_scenic_link_source = "scenic_edge_links"
                elif "poi_edge_links" in tables:
                    self._edge_detail_scenic_link_source = "poi_edge_links"
                elif "a1_poi_edge_links" in tables:
                    self._edge_detail_scenic_link_source = "a1_poi_edge_links"
                self._edge_detail_metadata_ready = True
            selected = self._edge_detail_selected_columns
            edge_key = self._edge_detail_edge_key
            has_effective_signals = self._edge_detail_has_effective_signals
            scenic_link_source = self._edge_detail_scenic_link_source
            for offset in range(0, len(missing), 800):
                chunk = missing[offset:offset + 800]
                placeholders = ",".join("?" for _ in chunk)
                selected_without_key = [name for name in selected if name != edge_key]
                selected_sql = ",".join(
                    [f"{edge_key} AS edge_order", *selected_without_key]
                )
                query = f"SELECT {selected_sql} FROM edges WHERE {edge_key} IN ({placeholders})"
                names = [description[0] for description in connection.execute(query, chunk).description]
                for row in connection.execute(query, chunk):
                    item = dict(zip(names, row))
                    edge_order = int(item["edge_order"])
                    position = self.edge_position_by_id[edge_order]
                    distance = float(item.get("length_m") or 0.0)
                    time_s = float(item.get("v3_base_travel_time_s_est") or 0.0)
                    geometry = _parse_linestring_geometry(
                        item.get("geometry_wkt") or item.get("geometry")
                    )
                    source_id = self.node_ids[int(self.edge_sources[position])]
                    target_id = self.node_ids[int(self.indices[position])]
                    source_lat, source_lon = self.coordinates[source_id]
                    target_lat, target_lon = self.coordinates[target_id]
                    if geometry:
                        first, last = geometry[0], geometry[-1]
                        first_to_source = (first["lat"] - source_lat) ** 2 + (first["lon"] - source_lon) ** 2
                        last_to_source = (last["lat"] - source_lat) ** 2 + (last["lon"] - source_lon) ** 2
                        if last_to_source < first_to_source:
                            geometry.reverse()
                    else:
                        geometry = [
                            {"lat": source_lat, "lon": source_lon},
                            {"lat": target_lat, "lon": target_lon},
                        ]
                    try:
                        scenic_v3_ids = json.loads(item.get("v3_scenic_poi_ids_json") or "[]")
                    except (TypeError, ValueError):
                        scenic_v3_ids = []
                    try:
                        charging_v3_ids = json.loads(item.get("v3_car_charging_poi_ids_json") or "[]")
                    except (TypeError, ValueError):
                        charging_v3_ids = []
                    scenic_value = max(
                        float(item.get("v3_scenic_unique_count_candidate") or 0.0),
                        float(item.get("v3_scenic_core_count_candidate") or 0.0)
                        + 0.5 * float(item.get("v3_scenic_extra_count_candidate") or 0.0),
                        float(item.get("scenic_count_amap") or 0.0),
                    )
                    result[edge_order] = {
                        "edge_order": edge_order,
                        "osm_edge_id": str(item.get("edge_id") or edge_order),
                        "distance": distance,
                        "travel_time_s": time_s,
                        "geometry": geometry,
                        "elevation_start_m": float(item.get("elevation_start_m") or 0.0),
                        "elevation_end_m": float(item.get("elevation_end_m") or 0.0),
                        "grade_pct": float(item.get("grade_pct") or 0.0),
                        "elevation_gain_m": float(item.get("elevation_gain_m") or 0.0),
                        "elevation_loss_m": float(item.get("elevation_loss_m") or 0.0),
                        "max_gradient_pct": float(item.get("max_gradient_pct") or 0.0),
                        "terrain_quality_ok": bool(self.elevation_quality_ok[position]),
                        "signal_count": int(self.signal_counts[self.edge_position_by_id[edge_order]]),
                        "signal_wait_s": float(self.signal_wait_s[self.edge_position_by_id[edge_order]]),
                        "scenic_count": int(round(scenic_value)),
                        "scenic_core_count": int(item.get("v3_scenic_core_count_candidate") or 0),
                        "scenic_extra_count": int(item.get("v3_scenic_extra_count_candidate") or 0),
                        "scenic_amap_count": int(item.get("scenic_count_amap") or 0),
                        "scenic_nearest_m": item.get("scenic_nearest_m"),
                        # Internal route enrichment deduplicates these IDs over
                        # the full path, then removes this helper field from the
                        # public per-edge response.
                        "scenic_poi_ids": [],
                        "scenic_v3_poi_ids": [str(poi_id) for poi_id in scenic_v3_ids],
                        "scenic_poi_source": scenic_link_source,
                        "charging_count": int(self.charging_counts[self.edge_position_by_id[edge_order]]),
                        "charging_v3_poi_ids": [str(poi_id) for poi_id in charging_v3_ids],
                        "charging_amap_count": int(item.get("charging_count_amap") or 0),
                        "charging_nearest_m": item.get("charging_nearest_m"),
                        "observed_speed_kph": float(item.get("observed_speed_kmh") or 0.0),
                        "observed_speed_points": int(item.get("observed_speed_pts") or 0),
                        "observed_speed_status": str(item.get("observed_speed_status") or ""),
                        "highway": str(item.get("highway") or ""),
                        "name": str(item.get("name") or "OSM 道路"),
                        "toll": str(item.get("toll") or ""),
                    }
                if has_effective_signals:
                    for edge_order, signal_ids_json in connection.execute(
                        f"SELECT edge_order,signal_ids_json FROM a1_edge_signal_effective "
                        f"WHERE edge_order IN ({placeholders})", chunk,
                    ):
                        if int(edge_order) in result:
                            result[int(edge_order)]["signal_ids"] = json.loads(signal_ids_json)
                if scenic_link_source == "scenic_edge_links":
                    scenic_rows = connection.execute(
                        f"SELECT graphml_edge_order,poi_id FROM scenic_edge_links "
                        f"WHERE graphml_edge_order IN ({placeholders})", chunk,
                    )
                elif scenic_link_source == "poi_edge_links":
                    scenic_rows = connection.execute(
                        f"SELECT graphml_edge_order,poi_id FROM poi_edge_links "
                        f"WHERE category IN ('scenic_core','scenic_extra') "
                        f"AND graphml_edge_order IN ({placeholders})", chunk,
                    )
                elif scenic_link_source == "a1_poi_edge_links":
                    scenic_rows = connection.execute(
                        f"SELECT edge_order,poi_id FROM a1_poi_edge_links "
                        f"WHERE poi_kind='scenic' AND edge_order IN ({placeholders})", chunk,
                    )
                else:
                    scenic_rows = ()
                for edge_order, poi_id in scenic_rows:
                    if int(edge_order) in result:
                        result[int(edge_order)]["scenic_poi_ids"].append(str(poi_id))
        for edge_id in missing:
            self._edge_detail_cache[edge_id] = result[edge_id]
            self._edge_detail_cache.move_to_end(edge_id)
        while len(self._edge_detail_cache) > self._edge_detail_cache_limit:
            self._edge_detail_cache.popitem(last=False)
        return [result[int(edge_id)] for edge_id in edge_ids]

    def charging_stops(self, edge_ids: list[int], *, limit: int = 100) -> list[dict]:
        """Return deduplicated A1 charging candidates linked to a route."""
        if not edge_ids or limit <= 0:
            return []
        edge_index = {int(edge_id): index for index, edge_id in enumerate(edge_ids)}
        cumulative_m = [0.0]
        for edge_id in edge_ids:
            position = self.edge_position_by_id[int(edge_id)]
            cumulative_m.append(cumulative_m[-1] + float(self.distances_m[position]))
        stops: dict[str, dict] = {}
        with sqlite3.connect(self.database) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "a1_poi_edge_links" not in tables or "a1_poi_charging" not in tables:
                return []
            for offset in range(0, len(edge_ids), 800):
                chunk = [int(edge_id) for edge_id in edge_ids[offset:offset + 800]]
                placeholders = ",".join("?" for _ in chunk)
                query = (
                    "SELECT l.edge_order,l.poi_id,l.distance_m,p.name,p.facility_class,p.access_status,"
                    "p.lon_wgs84,p.lat_wgs84 "
                    "FROM a1_poi_edge_links l JOIN a1_poi_charging p ON p.amap_id=l.poi_id "
                    f"WHERE l.poi_kind='charging' AND l.is_filtered_car_charging=1 AND l.edge_order IN ({placeholders})"
                )
                for edge_id, poi_id, road_distance, name, facility, access, lon, lat in connection.execute(query, chunk):
                    index = edge_index.get(int(edge_id))
                    if index is None or lat is None or lon is None:
                        continue
                    key = str(poi_id)
                    candidate = {
                        "id": key,
                        "name": str(name or "充电站候选"),
                        "lat": float(lat), "lon": float(lon),
                        "facility_class": str(facility or ""),
                        "access_status": str(access or "unknown_not_verified"),
                        "distance_to_road_m": round(float(road_distance or 0.0), 3),
                        "route_edge_id": int(edge_id),
                        "route_edge_index": index,
                        "route_distance_m": round(cumulative_m[index], 3),
                        "data_status": "candidate_not_live_availability",
                    }
                    previous = stops.get(key)
                    if previous is None or (candidate["route_edge_index"], candidate["distance_to_road_m"]) < (
                        previous["route_edge_index"], previous["distance_to_road_m"]
                    ):
                        stops[key] = candidate
        return sorted(stops.values(), key=lambda item: (item["route_edge_index"], item["distance_to_road_m"]))[:limit]

    def charging_candidates_near(
        self, lat: float, lon: float, *, radius_km: float = 15.0, limit: int = 8,
    ) -> list[dict]:
        """Return charging candidates near a coordinate, with edge endpoints."""
        if radius_km <= 0 or limit <= 0:
            return []
        lat = float(lat)
        lon = float(lon)
        dlat = radius_km / 111.0
        dlon = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.1))
        with sqlite3.connect(self.database) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "a1_poi_edge_links" not in tables or "a1_poi_charging" not in tables:
                return []
            rows = connection.execute(
                "SELECT p.amap_id,p.name,p.lon_wgs84,p.lat_wgs84,l.edge_order,e.from_node,e.to_node "
                "FROM a1_poi_charging p "
                "JOIN a1_poi_edge_links l ON p.amap_id=l.poi_id "
                "JOIN edges e ON e.edge_order=l.edge_order "
                "WHERE l.poi_kind='charging' AND l.is_filtered_car_charging=1 "
                "AND p.lon_wgs84 BETWEEN ? AND ? AND p.lat_wgs84 BETWEEN ? AND ?",
                (lon - dlon, lon + dlon, lat - dlat, lat + dlat),
            )
            candidates: dict[tuple[str, int], dict] = {}
            for poi_id, name, poi_lon, poi_lat, edge_id, from_node, to_node in rows:
                if poi_lat is None or poi_lon is None:
                    continue
                distance_m = 111000.0 * math.hypot(
                    float(poi_lat) - lat,
                    (float(poi_lon) - lon) * math.cos(math.radians(lat)),
                )
                if distance_m > radius_km * 1000.0:
                    continue
                key = (str(poi_id), int(edge_id))
                candidates[key] = {
                    "id": str(poi_id),
                    "name": str(name or "充电站候选"),
                    "lat": float(poi_lat),
                    "lon": float(poi_lon),
                    "edge_id": int(edge_id),
                    "from_node": str(from_node),
                    "to_node": str(to_node),
                    "distance_m": round(distance_m, 1),
                }
        return sorted(candidates.values(), key=lambda item: item["distance_m"])[:limit]

    def prepare_algorithm(self, algorithm: str, *, profile: str = "shortest") -> dict:
        view = self._get_profile(profile)
        with self.query_lock:
            if algorithm in {"Dijkstra", "双向 Dijkstra"}:
                self._init_dijkstra(view, algorithm == "双向 Dijkstra")
                key = "bidirectional_dijkstra" if algorithm == "双向 Dijkstra" else "dijkstra"
            elif algorithm == "A*":
                self._init_astar(view)
                key = "astar"
            elif algorithm == "双向 A*":
                self._init_bidirectional_astar(view)
                key = "bidirectional_astar"
            elif algorithm == "CH":
                self._init_ch(view)
                key = "ch"
            else:
                raise ValueError(f"不支持的 A3 算法：{algorithm}")
            return {
                "algorithm": algorithm,
                "preprocess_ms": view.preprocess_ms.get(key, 0.0),
                "cache_load_ms": view.cache_load_ms.get(key, 0.0),
                "ready": True,
            }

    def plan(
        self, start: str, target: str, algorithm: str, *,
        capture_snapshots: bool = False, profile: str = "shortest",
        avoid_highway: bool = False, avoid_traffic: bool = False,
        avoid_toll: bool = False,
        use_observed_speed: bool = False, prefer_scenic: bool = False,
        prefer_charging: bool = False, include_edge_details: bool = True,
        _profile_override: _GraphProfile | None = None,
    ) -> dict:
        source, goal = self.node_index[str(start)], self.node_index[str(target)]
        started = time.perf_counter()
        with self.query_lock:
            view = _profile_override or self._get_profile(
                profile, avoid_highway=avoid_highway, avoid_traffic=avoid_traffic,
                avoid_toll=avoid_toll,
                use_observed_speed=use_observed_speed, prefer_scenic=prefer_scenic,
                prefer_charging=prefer_charging,
            )
            nodes = np.empty(len(self.node_ids), dtype=np.int64)
            edges = np.empty(len(self.node_ids), dtype=np.int64)
            trace = np.empty(len(self.node_ids), dtype=np.int64) if capture_snapshots else np.empty(0, dtype=np.int64)
            trace_ptr = trace.ctypes.data_as(I64_P) if capture_snapshots else I64_P()
            node_count, edge_count, trace_count = ct.c_int64(), ct.c_int64(), ct.c_int64()
            distance = ct.c_double()
            expanded, pushed, scanned, evaluations, elapsed = [ct.c_uint64() for _ in range(5)]

            if algorithm in {"Dijkstra", "双向 Dijkstra"}:
                bidirectional = algorithm == "双向 Dijkstra"
                library, handle = self._init_dijkstra(view, bidirectional)
                version = "A3 C++ 双向 Dijkstra B2" if bidirectional else "A3 C++ Dijkstra L4"
                status = library.dijkstra_run(
                    handle, 5 if bidirectional else 4, source, goal,
                    nodes.ctypes.data_as(I64_P), nodes.size,
                    edges.ctypes.data_as(I64_P), edges.size,
                    ct.byref(node_count), ct.byref(edge_count), ct.byref(distance),
                    ct.byref(expanded), ct.byref(elapsed), trace_ptr, trace.size,
                    ct.byref(trace_count),
                )
                prep_key = "bidirectional_dijkstra" if bidirectional else "dijkstra"
            elif algorithm == "A*":
                library, handle = self._init_astar(view)
                version = "A3 C++ A* L4 H0"
                status = library.astar_run(
                    handle, 5, 0, 0, source, goal,
                    nodes.ctypes.data_as(I64_P), nodes.size,
                    edges.ctypes.data_as(I64_P), edges.size,
                    ct.byref(node_count), ct.byref(edge_count), ct.byref(distance),
                    ct.byref(expanded), ct.byref(pushed), ct.byref(scanned),
                    ct.byref(evaluations), ct.byref(elapsed), trace_ptr, trace.size,
                    ct.byref(trace_count),
                )
                prep_key = "astar"
            elif algorithm == "双向 A*":
                library, handle = self._init_bidirectional_astar(view)
                version = "A3 C++ 双向 A* L4 BAE* MAX-8"
                status = library.bidirectional_astar_run(
                    handle, source, goal, nodes.ctypes.data_as(I64_P), nodes.size,
                    edges.ctypes.data_as(I64_P), edges.size, ct.byref(node_count),
                    ct.byref(edge_count), ct.byref(distance), ct.byref(expanded),
                    ct.byref(pushed), ct.byref(scanned), ct.byref(evaluations),
                    ct.byref(elapsed), trace_ptr, trace.size, ct.byref(trace_count),
                )
                prep_key = "bidirectional_astar"
            elif algorithm == "CH":
                library, handle = self._init_ch(view)
                version = "A3 C++ CH"
                status = library.ch_run(
                    handle, source, goal, nodes.ctypes.data_as(I64_P), nodes.size,
                    edges.ctypes.data_as(I64_P), edges.size, ct.byref(node_count),
                    ct.byref(edge_count), ct.byref(distance), ct.byref(expanded),
                    ct.byref(pushed), ct.byref(elapsed), trace_ptr, trace.size,
                    ct.byref(trace_count),
                )
                prep_key = "ch"
            else:
                raise ValueError(f"不支持的 A3 算法：{algorithm}")

        if status != 0:
            raise RuntimeError(f"A3 C++ {algorithm} 查询失败：状态码 {status}")
        path = [self.node_ids[index] for index in nodes[:node_count.value].tolist()]
        edge_ids = [int(edge_id) for edge_id in edges[:edge_count.value].tolist()]
        edge_path = self._edge_details(edge_ids) if include_edge_details else []
        trace_nodes = [self.node_ids[index] for index in trace[:trace_count.value].tolist()]
        snapshots = []
        if capture_snapshots:
            expanded_ids: set[str] = set()
            frontier_ids: dict[str, None] = {}
            for offset in range(0, len(trace_nodes), 25):
                group = trace_nodes[offset:offset + 25]
                expanded_ids.update(group)
                for node_id in expanded_ids:
                    frontier_ids.pop(node_id, None)
                for node_id in group:
                    node_index = self.node_index.get(node_id)
                    if node_index is None:
                        continue
                    begin, end = view.indptr[node_index], view.indptr[node_index + 1]
                    for neighbor_index in view.indices[begin:end].tolist():
                        neighbor_id = self.node_ids[int(neighbor_index)]
                        if neighbor_id not in expanded_ids:
                            frontier_ids.setdefault(neighbor_id, None)
                snapshots.append({
                    "current": group[-1], "expandedDelta": group,
                    "frontier": list(frontier_ids)[:160],
                    "frontierCount": len(frontier_ids),
                })
        return {
            "path": path, "edges": edge_path, "edge_ids": edge_ids,
            "snapshots": snapshots, "expanded": int(expanded.value),
            "algorithm_version": version, "backend": "a3-cpp",
            "algorithm": algorithm, "objective": profile,
            "cost": float(distance.value) if np.isfinite(distance.value) else None,
            "kernel_ms": elapsed.value / 1_000_000,
            "server_search_ms": (time.perf_counter() - started) * 1000,
            "preprocess_ms": view.preprocess_ms.get(prep_key, 0.0),
            "cache_load_ms": view.cache_load_ms.get(prep_key, 0.0),
        }

    def request_astar_session(self, initial_weights: np.ndarray) -> "RequestAStarSession":
        weights = np.ascontiguousarray(initial_weights, dtype=np.float64)
        if weights.shape != self.weights.shape:
            raise ValueError("请求边权数量与路网边数不一致")
        with self.query_lock:
            if self._request_profile is None:
                self._request_profile = _GraphProfile(
                    "request-astar", "request", self.indptr, self.indices, weights,
                    self.edge_ids, self.edge_sources, "request-astar",
                )
        return RequestAStarSession(self, self._request_profile)

    def close(self) -> None:
        if self._request_profile is not None:
            self._close_profile(self._request_profile)
            self._request_profile = None
        for profile in self.profiles.values():
            self._close_profile(profile)
        self.profiles.clear()


class RequestAStarSession:
    """One request-scoped A* graph whose weights can change between candidates."""

    def __init__(self, backend: A3RouteBackend, profile: _GraphProfile):
        self.backend = backend
        self.profile = profile
        self.closed = False
        self.update_ms = 0.0

    def plan(
        self, start: str, target: str, weights: np.ndarray, *,
        capture_snapshots: bool = False, include_edge_details: bool = True,
    ) -> dict:
        if self.closed:
            raise RuntimeError("请求级 A* 会话已经关闭")
        with self.backend.query_lock:
            self.update_ms += self.backend._update_astar_weights(self.profile, weights)
            result = self.backend.plan(
                start, target, "A*", capture_snapshots=capture_snapshots,
                profile="request", include_edge_details=include_edge_details,
                _profile_override=self.profile,
            )
        result["weight_update_ms"] = self.update_ms
        return result

    def close(self) -> None:
        if not self.closed:
            # The graph is shared by all request sessions and is destroyed with
            # the backend. Each plan call updates weights and searches while
            # holding query_lock, so concurrent HTTP requests remain isolated.
            self.closed = True

    def __enter__(self) -> "RequestAStarSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def get_backend(dataset: str, database: Path) -> A3RouteBackend:
    with LOCK:
        if dataset not in BACKENDS:
            BACKENDS[dataset] = A3RouteBackend(dataset, database)
        return BACKENDS[dataset]


def close_backends() -> None:
    with LOCK:
        for backend in BACKENDS.values():
            backend.close()
        BACKENDS.clear()
