#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G4 / A5 外部路线查询模块（OSRM + Valhalla）。

设计目标
--------
1. G4 后端收到前端“现场新选”的起终点后，可直接调用 :func:`query_routes`，
   一次查询 OSRM 和/或 Valhalla，不需要 OD 编号，也不依赖预存路线。
2. 两个平台独立执行、独立超时、独立返回状态。任一平台超时、无路线或响应异常，
   都不影响另一个平台的成功结果。
3. 输出统一为 WGS84、GeoJSON LineString、``[经度, 纬度]``、米、秒。
   ``duration_s`` 是平台预计行车时间，不是接口请求耗时；请求耗时见
   ``result["meta"]["elapsed_ms"]``。

主要接口
--------
``query_routes(origin, destination, providers=("osrm","valhalla"), config=None)``
    联网查询，返回统一 envelope。

``normalize_osrm_response(payload, origin, destination)`` /
``normalize_valhalla_response(payload, origin, destination)``
    把已经保存的原始 JSON 转成统一格式；不联网，便于回放与回归测试。

``ExternalRouteConfig``
    服务地址、超时、User-Agent、响应体上限。也可用环境变量配置。

``read_od_table(path)``
    读取 A5 现有 OD 核验 CSV，仅用于批量联调/回归；查询函数本身不依赖它。

坐标约定
--------
输入、输出、几何全部使用 **WGS84**，顺序统一为 **``[经度, 纬度]``**。
若调用方只有 ``{"lat":..., "lon":...}`` 字典，也接受显式键名，避免经纬度写反。

状态值
------
``ok``            成功，geometry / distance_m / duration_s 可用
``no_route``      服务正常响应，但明确表示两点之间没有可规划路线
``timeout``       在配置时限内没有完成请求
``service_error`` HTTP 错误、网络错误、响应结构异常、几何/单位不可解析等

本文件只依赖 Python 标准库，Python 3.10+。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import socket
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, fields, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

__version__ = "1.0.0"

__all__ = [
    "ExternalRouteConfig",
    "query_routes",
    "normalize_osrm_response",
    "normalize_valhalla_response",
    "read_od_table",
    "STATUS_OK",
    "STATUS_NO_ROUTE",
    "STATUS_TIMEOUT",
    "STATUS_SERVICE_ERROR",
    "STATUS_LABELS",
    "PROVIDERS",
    "__version__",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

PROVIDER_OSRM = "osrm"
PROVIDER_VALHALLA = "valhalla"
PROVIDERS: tuple[str, ...] = (PROVIDER_OSRM, PROVIDER_VALHALLA)

STATUS_OK = "ok"
STATUS_NO_ROUTE = "no_route"
STATUS_TIMEOUT = "timeout"
STATUS_SERVICE_ERROR = "service_error"

STATUS_LABELS = {
    STATUS_OK: "成功",
    STATUS_NO_ROUTE: "无路线",
    STATUS_TIMEOUT: "超时",
    STATUS_SERVICE_ERROR: "服务错误",
}

DEFAULT_OSRM_BASE_URL = "https://router.project-osrm.org"
DEFAULT_VALHALLA_ROUTE_URL = "https://valhalla1.openstreetmap.de/route"
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_MAX_RESPONSE_BYTES = 12 * 1024 * 1024  # 12 MiB，与旧脚本一致
DEFAULT_USER_AGENT = (
    "G4-A5-external-routes/1.0 "
    "(Python urllib; university coursework; low-volume sequential use)"
)

# OSRM 文档中“没有路线/无法吸附”的状态值。
OSRM_NO_ROUTE_CODES = frozenset({"NoRoute", "NoSegment", "NoTrips", "NoTable"})

# Valhalla 的常见“无路线”错误码（不同版本可能不同，因此同时做文本判断）。
VALHALLA_NO_ROUTE_CODES = frozenset({171, 442, 443})
VALHALLA_NO_ROUTE_HINTS = (
    "no path",
    "no route",
    "could not find",
    "cannot find",
    "unable to find",
    "no suitable",
    "not found",
    "无法找到",
    "没有路线",
    "无路线",
)

# OD 表列名兼容（仅批量联调使用）。
_OD_ID_KEYS = ("编号", "OD编号", "od_id", "id")
_OD_START_LON_KEYS = ("起点经度_WGS84", "起点经度", "start_lon", "origin_lon")
_OD_START_LAT_KEYS = ("起点纬度_WGS84", "起点纬度", "start_lat", "origin_lat")
_OD_END_LON_KEYS = ("终点经度_WGS84", "终点经度", "end_lon", "destination_lon")
_OD_END_LAT_KEYS = ("终点纬度_WGS84", "终点纬度", "end_lat", "destination_lat")
_OD_START_POINT_KEYS = ("起点_WGS84经纬度", "起点经纬度", "start_point")
_OD_END_POINT_KEYS = ("终点_WGS84经纬度", "终点经纬度", "end_point")
_OD_START_NAME_KEYS = ("起点名称或节点", "起点", "start_name", "origin_name")
_OD_END_NAME_KEYS = ("终点名称或节点", "终点", "end_name", "destination_name")
_OD_SCENE_KEYS = ("场景", "scene", "说明")


class _ProviderError(Exception):
    """平台响应可解析，但业务状态不是成功。"""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class ExternalRouteConfig:
    """外部路线查询配置。

    ``osrm_base_url`` 可以是服务根地址（如 ``https://router.project-osrm.org``），
    也可以直接给到 ``.../route/v1/driving``。
    ``valhalla_route_url`` 是完整 ``/route`` 地址；只给根地址时自动补 ``/route``。
    """

    osrm_base_url: str = DEFAULT_OSRM_BASE_URL
    valhalla_route_url: str = DEFAULT_VALHALLA_ROUTE_URL
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    user_agent: str = DEFAULT_USER_AGENT

    def __post_init__(self) -> None:
        if not str(self.osrm_base_url).strip():
            raise ValueError("osrm_base_url 不能为空")
        if not str(self.valhalla_route_url).strip():
            raise ValueError("valhalla_route_url 不能为空")
        timeout = float(self.timeout_s)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError(f"timeout_s 必须是正数，收到：{self.timeout_s!r}")
        if timeout > 300:
            raise ValueError("timeout_s 不建议超过 300 秒")
        max_bytes = int(self.max_response_bytes)
        if max_bytes < 1024:
            raise ValueError("max_response_bytes 至少为 1024")
        object.__setattr__(self, "timeout_s", timeout)
        object.__setattr__(self, "max_response_bytes", max_bytes)

    @classmethod
    def from_env(cls) -> "ExternalRouteConfig":
        """从环境变量读取配置。

        ``G4_OSRM_BASE_URL``、``G4_VALHALLA_URL``、``G4_EXTERNAL_TIMEOUT_S``。
        未设置时使用公开演示服务默认值。
        """

        timeout_raw = os.environ.get("G4_EXTERNAL_TIMEOUT_S", "").strip()
        try:
            timeout = float(timeout_raw) if timeout_raw else DEFAULT_TIMEOUT_S
        except ValueError as exc:
            raise ValueError(
                f"环境变量 G4_EXTERNAL_TIMEOUT_S 不是数字：{timeout_raw!r}"
            ) from exc

        max_raw = os.environ.get("G4_EXTERNAL_MAX_BYTES", "").strip()
        try:
            max_bytes = int(max_raw) if max_raw else DEFAULT_MAX_RESPONSE_BYTES
        except ValueError as exc:
            raise ValueError(
                f"环境变量 G4_EXTERNAL_MAX_BYTES 不是整数：{max_raw!r}"
            ) from exc

        return cls(
            osrm_base_url=os.environ.get("G4_OSRM_BASE_URL", DEFAULT_OSRM_BASE_URL),
            valhalla_route_url=os.environ.get(
                "G4_VALHALLA_URL", DEFAULT_VALHALLA_ROUTE_URL
            ),
            timeout_s=timeout,
            max_response_bytes=max_bytes,
            user_agent=os.environ.get("G4_EXTERNAL_USER_AGENT", DEFAULT_USER_AGENT),
        )


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------


def _as_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} 不能是布尔值")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 不是数字：{value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} 不是有限数：{value!r}")
    return number


def _normalize_point(value: Any, label: str) -> tuple[float, float]:
    """接受 ``[lon, lat]`` 或显式 ``{"lon":..., "lat":...}``。"""

    if isinstance(value, Mapping):
        lon_raw = value.get("lon", value.get("lng", value.get("longitude")))
        lat_raw = value.get("lat", value.get("latitude"))
        if lon_raw is None or lat_raw is None:
            raise ValueError(
                f"{label} 字典必须包含 lon/lng 与 lat，收到键：{sorted(map(str, value))}"
            )
    else:
        if isinstance(value, (str, bytes)):
            raise ValueError(f"{label} 必须是 [lon, lat] 或字典，不能是字符串")
        try:
            items = list(value)
        except TypeError as exc:
            raise ValueError(f"{label} 必须是 [lon, lat] 或字典") from exc
        if len(items) != 2:
            raise ValueError(f"{label} 必须是两个数字 [lon, lat]，收到 {len(items)} 个值")
        lon_raw, lat_raw = items

    lon = _as_finite_float(lon_raw, f"{label}.lon")
    lat = _as_finite_float(lat_raw, f"{label}.lat")
    if not -180.0 <= lon <= 180.0:
        raise ValueError(f"{label}.lon 超出 [-180, 180]：{lon}")
    if not -90.0 <= lat <= 90.0:
        raise ValueError(f"{label}.lat 超出 [-90, 90]：{lat}")
    return lon, lat


def _normalize_providers(providers: Any) -> list[str]:
    if providers is None:
        return list(PROVIDERS)
    if isinstance(providers, str):
        parts = [p.strip().lower() for p in re.split(r"[,;]", providers) if p.strip()]
    else:
        try:
            raw_parts = list(providers)
        except TypeError as exc:
            raise ValueError("providers 必须是字符串或字符串序列") from exc
        parts = []
        for item in raw_parts:
            if not isinstance(item, str):
                raise ValueError(f"providers 中包含非字符串：{item!r}")
            if item.strip():
                parts.append(item.strip().lower())

    expanded: list[str] = []
    for part in parts:
        if part in ("both", "all", "*"):
            expanded.extend(PROVIDERS)
        elif part in PROVIDERS:
            expanded.append(part)
        else:
            raise ValueError(
                f"不支持的平台：{part!r}；可选 osrm、valhalla、both"
            )

    if not expanded:
        raise ValueError("providers 不能为空")

    # 去重但保留调用方顺序
    seen: set[str] = set()
    ordered = [p for p in expanded if not (p in seen or seen.add(p))]
    return ordered


def _coerce_config(config: Any) -> ExternalRouteConfig:
    if config is None:
        return ExternalRouteConfig.from_env()
    if isinstance(config, ExternalRouteConfig):
        return config
    if isinstance(config, Mapping):
        allowed = {item.name for item in fields(ExternalRouteConfig)}
        unknown = set(config) - allowed
        if unknown:
            raise ValueError(f"未知配置项：{sorted(map(str, unknown))}")
        return ExternalRouteConfig(**dict(config))
    raise TypeError("config 必须是 ExternalRouteConfig、字典或 None")


# ---------------------------------------------------------------------------
# 几何 / 单位 / 状态解析
# ---------------------------------------------------------------------------


def _base_result(provider: str) -> dict[str, Any]:
    """每个平台始终返回同一组键，失败时值为 None，便于前端判空。"""

    return {
        "provider": provider,
        "status": STATUS_SERVICE_ERROR,
        "geometry": None,
        "distance_m": None,
        "duration_s": None,
        "snapped_origin": None,
        "snapped_destination": None,
        "error": None,
        "meta": {
            "request_url": None,
            "http_status": None,
            "elapsed_ms": None,
            "snap_distance_origin_m": None,
            "snap_distance_destination_m": None,
            "distance_source": None,
            "duration_source": None,
        },
    }


def _set_failure(result: dict[str, Any], status: str, message: str) -> None:
    result["status"] = status
    result["geometry"] = None
    result["distance_m"] = None
    result["duration_s"] = None
    result["snapped_origin"] = None
    result["snapped_destination"] = None
    result["error"] = message.strip() or STATUS_LABELS.get(status, status)
    meta = result.get("meta")
    if isinstance(meta, dict):
        meta["snap_distance_origin_m"] = None
        meta["snap_distance_destination_m"] = None
        meta["distance_source"] = None
        meta["duration_source"] = None


def _validate_metrics(distance_m: Any, duration_s: Any, provider: str) -> tuple[float, float]:
    try:
        distance = float(distance_m)
        duration = float(duration_s)
    except (TypeError, ValueError) as exc:
        raise _ProviderError(
            STATUS_SERVICE_ERROR, f"{provider} 缺少可解析的距离或预计时间"
        ) from exc
    if not math.isfinite(distance) or not math.isfinite(duration):
        raise _ProviderError(
            STATUS_SERVICE_ERROR, f"{provider} 距离或预计时间不是有限数"
        )
    if distance < 0 or duration < 0:
        raise _ProviderError(
            STATUS_SERVICE_ERROR,
            f"{provider} 距离或预计时间为负：distance={distance}, duration={duration}",
        )
    return distance, duration


def _geojson_linestring(geometry: Any, provider: str) -> dict[str, Any]:
    if not isinstance(geometry, Mapping):
        raise _ProviderError(
            STATUS_SERVICE_ERROR, f"{provider} 响应中没有 GeoJSON geometry"
        )
    if geometry.get("type") != "LineString":
        raise _ProviderError(
            STATUS_SERVICE_ERROR,
            f"{provider} geometry.type={geometry.get('type')!r}，不是 LineString",
        )
    raw_coords = geometry.get("coordinates")
    if not isinstance(raw_coords, list) or len(raw_coords) < 2:
        raise _ProviderError(
            STATUS_SERVICE_ERROR, f"{provider} 路线几何顶点少于 2 个"
        )

    coordinates: list[list[float]] = []
    for index, point in enumerate(raw_coords):
        if isinstance(point, (str, bytes)) or not isinstance(point, Sequence):
            raise _ProviderError(
                STATUS_SERVICE_ERROR, f"{provider} 几何第 {index} 个顶点不是坐标数组"
            )
        if len(point) < 2:
            raise _ProviderError(
                STATUS_SERVICE_ERROR, f"{provider} 几何第 {index} 个顶点缺少经纬度"
            )
        lon = _as_finite_float(point[0], f"{provider} 几何第 {index} 个顶点经度")
        lat = _as_finite_float(point[1], f"{provider} 几何第 {index} 个顶点纬度")
        if not -180.0 <= lon <= 180.0 or not -90.0 <= lat <= 90.0:
            raise _ProviderError(
                STATUS_SERVICE_ERROR,
                f"{provider} 几何第 {index} 个顶点超出经纬度范围：[{lon}, {lat}]",
            )
        coordinates.append([lon, lat])

    return {"type": "LineString", "coordinates": coordinates}


def _decode_polyline6(encoded: str) -> list[list[float]]:
    """解码 Valhalla ``shape``（polyline6，纬度在前，精度 1e-6）。

    返回 ``[[lon, lat], ...]``。该算法复用 A5 旧 Cell 10/12 已验证实现，
    增加了字节范围和截断检查。
    """

    if not isinstance(encoded, str) or not encoded:
        raise ValueError("polyline6 为空或不是字符串")

    coordinates: list[list[float]] = []
    index = 0
    lat = 0
    lon = 0
    while index < len(encoded):
        deltas: list[int] = []
        for _ in range(2):
            value = 0
            shift = 0
            while True:
                if index >= len(encoded):
                    raise ValueError("polyline6 数据截断")
                byte = ord(encoded[index]) - 63
                index += 1
                if byte < 0 or byte > 63 or shift > 60:
                    raise ValueError("polyline6 数据格式错误")
                value |= (byte & 31) << shift
                shift += 5
                if byte < 32:
                    break
            deltas.append(~(value >> 1) if value & 1 else value >> 1)
        lat += deltas[0]
        lon += deltas[1]
        coordinates.append([lon / 1e6, lat / 1e6])
    return coordinates


def _snapped_point(value: Any) -> list[float] | None:
    """把 OSRM ``waypoints[].location`` 转成 [lon, lat]；无效则 None。"""

    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return None
    if len(value) < 2:
        return None
    try:
        lon = float(value[0])
        lat = float(value[1])
    except (TypeError, ValueError):
        return None
    if not math.isfinite(lon) or not math.isfinite(lat):
        return None
    if not -180.0 <= lon <= 180.0 or not -90.0 <= lat <= 90.0:
        return None
    return [lon, lat]


def _snap_distance(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _looks_like_no_route(code: Any, message: str) -> bool:
    try:
        numeric = int(code)
    except (TypeError, ValueError):
        numeric = None
    if numeric in VALHALLA_NO_ROUTE_CODES:
        return True
    text = (message or "").lower()
    return any(hint in text for hint in VALHALLA_NO_ROUTE_HINTS)


def _apply_osrm(
    payload: Any,
    result: dict[str, Any],
    origin: tuple[float, float],
    destination: tuple[float, float],
) -> None:
    if not isinstance(payload, Mapping):
        raise _ProviderError(STATUS_SERVICE_ERROR, "OSRM 返回的不是 JSON 对象")

    code = payload.get("code")
    message = str(payload.get("message") or "").strip()
    if code != "Ok":
        text = f"OSRM code={code!r}"
        if message:
            text += f"：{message}"
        if code in OSRM_NO_ROUTE_CODES:
            raise _ProviderError(STATUS_NO_ROUTE, text)
        raise _ProviderError(STATUS_SERVICE_ERROR, text)

    routes = payload.get("routes")
    if not isinstance(routes, list) or not routes:
        raise _ProviderError(STATUS_NO_ROUTE, "OSRM code=Ok，但 routes 为空")

    route = routes[0]
    if not isinstance(route, Mapping):
        raise _ProviderError(STATUS_SERVICE_ERROR, "OSRM routes[0] 不是对象")

    geometry = _geojson_linestring(route.get("geometry"), "OSRM")
    distance_m, duration_s = _validate_metrics(
        route.get("distance"), route.get("duration"), "OSRM"
    )

    result["geometry"] = geometry
    result["distance_m"] = distance_m
    result["duration_s"] = duration_s
    result["meta"]["distance_source"] = "OSRM route.distance [meters]"
    result["meta"]["duration_source"] = "OSRM route.duration [seconds]"

    waypoints = payload.get("waypoints")
    if isinstance(waypoints, list) and waypoints:
        first = waypoints[0] if isinstance(waypoints[0], Mapping) else None
        last = waypoints[-1] if isinstance(waypoints[-1], Mapping) else None
        if first is not None:
            result["snapped_origin"] = _snapped_point(first.get("location"))
            result["meta"]["snap_distance_origin_m"] = _snap_distance(
                first.get("distance")
            )
        if last is not None:
            result["snapped_destination"] = _snapped_point(last.get("location"))
            result["meta"]["snap_distance_destination_m"] = _snap_distance(
                last.get("distance")
            )

    result["status"] = STATUS_OK
    result["error"] = None


def _apply_valhalla(
    payload: Any,
    result: dict[str, Any],
    origin: tuple[float, float],
    destination: tuple[float, float],
) -> None:
    if not isinstance(payload, Mapping):
        raise _ProviderError(STATUS_SERVICE_ERROR, "Valhalla 返回的不是 JSON 对象")

    trip = payload.get("trip")
    if not isinstance(trip, Mapping):
        message = str(
            payload.get("error")
            or payload.get("status_message")
            or "Valhalla 未返回 trip 对象"
        ).strip()
        code = payload.get("error_code", payload.get("status_code"))
        status = STATUS_NO_ROUTE if _looks_like_no_route(code, message) else STATUS_SERVICE_ERROR
        raise _ProviderError(status, f"Valhalla：{message}")

    trip_status = trip.get("status", 0)
    try:
        trip_status_int = int(trip_status)
    except (TypeError, ValueError):
        trip_status_int = 0
    if trip_status_int != 0:
        message = str(
            trip.get("status_message") or f"trip.status={trip_status!r}"
        ).strip()
        status = STATUS_NO_ROUTE if _looks_like_no_route(trip_status_int, message) else STATUS_SERVICE_ERROR
        raise _ProviderError(status, f"Valhalla trip.status={trip_status_int}：{message}")

    legs = trip.get("legs")
    if not isinstance(legs, list) or not legs:
        raise _ProviderError(STATUS_SERVICE_ERROR, "Valhalla trip.legs 为空")

    coordinates: list[list[float]] = []
    for leg_index, leg in enumerate(legs):
        if not isinstance(leg, Mapping):
            raise _ProviderError(
                STATUS_SERVICE_ERROR, f"Valhalla trip.legs[{leg_index}] 不是对象"
            )
        shape = leg.get("shape")
        if not isinstance(shape, str) or not shape:
            raise _ProviderError(
                STATUS_SERVICE_ERROR, f"Valhalla trip.legs[{leg_index}].shape 为空"
            )
        try:
            part = _decode_polyline6(shape)
        except ValueError as exc:
            raise _ProviderError(
                STATUS_SERVICE_ERROR,
                f"Valhalla 路线 shape 解码失败：{exc}",
            ) from exc
        if coordinates and part and coordinates[-1] == part[0]:
            part = part[1:]
        coordinates.extend(part)

    if len(coordinates) < 2:
        raise _ProviderError(STATUS_SERVICE_ERROR, "Valhalla 路线几何顶点少于 2 个")
    for index, point in enumerate(coordinates):
        if not -180.0 <= point[0] <= 180.0 or not -90.0 <= point[1] <= 90.0:
            raise _ProviderError(
                STATUS_SERVICE_ERROR,
                f"Valhalla 几何第 {index} 个顶点超出经纬度范围：{point}",
            )

    summary = trip.get("summary")
    if not isinstance(summary, Mapping):
        raise _ProviderError(STATUS_SERVICE_ERROR, "Valhalla trip.summary 缺失")
    distance_value, duration_s = _validate_metrics(
        summary.get("length"), summary.get("time"), "Valhalla"
    )

    units = str(trip.get("units") or "kilometers").strip().lower()
    if units in ("kilometers", "kilometer", "km"):
        factor = 1000.0
        unit_label = "kilometers"
    elif units in ("miles", "mile", "mi"):
        factor = 1609.344
        unit_label = "miles"
    elif units in ("meters", "meter", "m"):
        factor = 1.0
        unit_label = "meters"
    else:
        raise _ProviderError(
            STATUS_SERVICE_ERROR, f"Valhalla 返回未知距离单位：{units!r}"
        )

    result["geometry"] = {"type": "LineString", "coordinates": coordinates}
    result["distance_m"] = distance_value * factor
    result["duration_s"] = duration_s
    result["meta"]["distance_source"] = (
        f"Valhalla trip.summary.length [{unit_label}] × {factor:g}"
    )
    result["meta"]["duration_source"] = "Valhalla trip.summary.time [seconds]"
    # 本接口的 trip.locations 是输入点，不是明确标注的吸附点；不臆造。
    result["snapped_origin"] = None
    result["snapped_destination"] = None
    result["status"] = STATUS_OK
    result["error"] = None


def _normalize_saved_response(
    payload: Any,
    origin: Any,
    destination: Any,
    provider: str,
) -> dict[str, Any]:
    origin_pt = _normalize_point(origin, "origin")
    destination_pt = _normalize_point(destination, "destination")
    result = _base_result(provider)
    try:
        if provider == PROVIDER_OSRM:
            _apply_osrm(payload, result, origin_pt, destination_pt)
        else:
            _apply_valhalla(payload, result, origin_pt, destination_pt)
    except _ProviderError as exc:
        _set_failure(result, exc.status, exc.message)
    except Exception as exc:  # 回放时也不抛异常，保持统一结构
        _set_failure(
            result,
            STATUS_SERVICE_ERROR,
            f"解析 {provider} 响应失败：{type(exc).__name__}: {exc}",
        )
    return result


def normalize_osrm_response(
    payload: Any, origin: Any, destination: Any
) -> dict[str, Any]:
    """把已保存的 OSRM 原始 JSON 转为统一结果，不联网。"""

    return _normalize_saved_response(payload, origin, destination, PROVIDER_OSRM)


def normalize_valhalla_response(
    payload: Any, origin: Any, destination: Any
) -> dict[str, Any]:
    """把已保存的 Valhalla 原始 JSON 转为统一结果，不联网。"""

    return _normalize_saved_response(payload, origin, destination, PROVIDER_VALHALLA)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


@dataclass
class _HttpResult:
    status: int | None
    elapsed_ms: float
    payload: Any = None
    error_kind: str | None = None  # timeout / network / http / json / too_large
    error: str = ""


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        text = str(reason).lower()
    else:
        text = str(exc).lower()
    return "timed out" in text or "timeout" in text


def _shorten(text: str, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _http_get_json(url: str, config: ExternalRouteConfig) -> _HttpResult:
    headers = {
        "User-Agent": config.user_agent,
        "Accept": "application/json",
    }
    request = Request(url, headers=headers)
    started = time.perf_counter()
    try:
        with urlopen(request, timeout=config.timeout_s) as response:
            status = getattr(response, "status", None)
            raw = response.read(config.max_response_bytes + 1)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
    except HTTPError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        payload = None
        body_text = ""
        try:
            body = exc.read(min(config.max_response_bytes, 64 * 1024))
            body_text = body.decode("utf-8", errors="replace")
            if body_text.strip():
                try:
                    payload = json.loads(body_text)
                except (json.JSONDecodeError, TypeError):
                    payload = None
        except Exception:
            body_text = ""
        detail = _shorten(body_text) if body_text else ""
        message = f"HTTP {exc.code}: {exc.reason}"
        if detail:
            message += f"；{detail}"
        return _HttpResult(
            status=exc.code,
            elapsed_ms=elapsed_ms,
            payload=payload,
            error_kind="http",
            error=message,
        )
    except (TimeoutError, socket.timeout) as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return _HttpResult(
            status=None,
            elapsed_ms=elapsed_ms,
            error_kind="timeout",
            error=f"请求超过 {config.timeout_s:g} 秒：{exc}",
        )
    except URLError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if _is_timeout_error(exc):
            return _HttpResult(
                status=None,
                elapsed_ms=elapsed_ms,
                error_kind="timeout",
                error=f"请求超过 {config.timeout_s:g} 秒：{exc.reason}",
            )
        return _HttpResult(
            status=None,
            elapsed_ms=elapsed_ms,
            error_kind="network",
            error=f"网络错误：{exc.reason}",
        )
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if _is_timeout_error(exc):
            return _HttpResult(
                status=None,
                elapsed_ms=elapsed_ms,
                error_kind="timeout",
                error=f"请求超过 {config.timeout_s:g} 秒：{exc}",
            )
        return _HttpResult(
            status=None,
            elapsed_ms=elapsed_ms,
            error_kind="network",
            error=f"网络错误：{type(exc).__name__}: {exc}",
        )

    if len(raw) > config.max_response_bytes:
        return _HttpResult(
            status=status,
            elapsed_ms=elapsed_ms,
            error_kind="too_large",
            error=f"响应超过 {config.max_response_bytes} 字节上限",
        )
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _HttpResult(
            status=status,
            elapsed_ms=elapsed_ms,
            error_kind="json",
            error=f"响应不是合法 JSON：{type(exc).__name__}: {exc}",
        )
    if not isinstance(payload, dict):
        return _HttpResult(
            status=status,
            elapsed_ms=elapsed_ms,
            error_kind="json",
            error="响应顶层不是 JSON 对象",
        )
    return _HttpResult(status=status, elapsed_ms=elapsed_ms, payload=payload)


def _build_osrm_url(
    origin: tuple[float, float], destination: tuple[float, float], config: ExternalRouteConfig
) -> str:
    base = str(config.osrm_base_url).rstrip("/")
    if not base.endswith("/route/v1/driving"):
        base += "/route/v1/driving"
    coords = f"{origin[0]:.7f},{origin[1]:.7f};{destination[0]:.7f},{destination[1]:.7f}"
    params = urlencode(
        {
            "overview": "full",
            "geometries": "geojson",
            "steps": "false",
            "alternatives": "false",
        }
    )
    return f"{base}/{coords}?{params}"


def _build_valhalla_url(
    origin: tuple[float, float], destination: tuple[float, float], config: ExternalRouteConfig
) -> str:
    base = str(config.valhalla_route_url).strip()
    if "?" in base:
        raise ValueError("valhalla_route_url 不应包含查询字符串")
    if not base.rstrip("/").endswith("/route"):
        base = base.rstrip("/") + "/route"
    payload = {
        "locations": [
            {"lat": origin[1], "lon": origin[0]},
            {"lat": destination[1], "lon": destination[0]},
        ],
        "costing": "auto",
        "units": "kilometers",
    }
    return base + "?" + urlencode(
        {"json": json.dumps(payload, separators=(",", ":"), ensure_ascii=False)}
    )


def _build_url(
    provider: str,
    origin: tuple[float, float],
    destination: tuple[float, float],
    config: ExternalRouteConfig,
) -> str:
    if provider == PROVIDER_OSRM:
        return _build_osrm_url(origin, destination, config)
    return _build_valhalla_url(origin, destination, config)


def _query_provider(
    provider: str,
    origin: tuple[float, float],
    destination: tuple[float, float],
    config: ExternalRouteConfig,
) -> dict[str, Any]:
    result = _base_result(provider)
    try:
        url = _build_url(provider, origin, destination, config)
    except Exception as exc:
        _set_failure(result, STATUS_SERVICE_ERROR, f"构造请求 URL 失败：{exc}")
        return result

    result["meta"]["request_url"] = url
    http = _http_get_json(url, config)
    result["meta"]["http_status"] = http.status
    result["meta"]["elapsed_ms"] = round(http.elapsed_ms, 1)

    if http.error_kind == "timeout":
        _set_failure(result, STATUS_TIMEOUT, http.error or "请求超时")
        return result

    if http.payload is None:
        status = STATUS_TIMEOUT if http.status in (408, 504) else STATUS_SERVICE_ERROR
        _set_failure(result, status, http.error or "服务未返回可解析的 JSON")
        return result

    try:
        if provider == PROVIDER_OSRM:
            _apply_osrm(http.payload, result, origin, destination)
        else:
            _apply_valhalla(http.payload, result, origin, destination)
    except _ProviderError as exc:
        _set_failure(result, exc.status, exc.message)
    except Exception as exc:
        _set_failure(
            result,
            STATUS_SERVICE_ERROR,
            f"解析 {provider} 响应失败：{type(exc).__name__}: {exc}",
        )
        return result

    if result["status"] == STATUS_OK and http.status is not None and http.status >= 400:
        _set_failure(
            result,
            STATUS_SERVICE_ERROR,
            f"HTTP {http.status}，但响应体可解析；按服务错误处理",
        )
    elif result["status"] != STATUS_OK and http.error:
        result["error"] = f"{result['error']}（{http.error}）"
    return result


def _empty_provider_result(provider: str, status: str, message: str) -> dict[str, Any]:
    result = _base_result(provider)
    _set_failure(result, status, message)
    return result


def query_routes(
    origin: Any,
    destination: Any,
    providers: Any = PROVIDERS,
    config: ExternalRouteConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """查询 OSRM / Valhalla，并返回统一格式。

    参数
    ----
    origin, destination:
        WGS84 坐标。推荐 ``(lon, lat)``；也接受 ``{"lon":..., "lat":...}``。
    providers:
        ``"osrm"``、``"valhalla"``、``"both"``，或它们的序列。
        只查一个平台时只返回该平台结果。
    config:
        :class:`ExternalRouteConfig`、同名字典或 ``None``（读环境变量）。

    返回
    ----
    dict:
        ``schema_version``、``coordinate_system``、``coordinate_order``、
        ``origin``、``destination``、``queried_at``、``elapsed_ms``、``results``。
        ``results`` 中每个平台固定包含 ``provider``、``status``、``geometry``、
        ``distance_m``、``duration_s``、``snapped_origin``、
        ``snapped_destination``、``error``、``meta``。

    任一平台失败不会抛异常；只有输入参数非法才抛 ``ValueError``。
    """

    origin_pt = _normalize_point(origin, "origin")
    destination_pt = _normalize_point(destination, "destination")
    wanted = _normalize_providers(providers)
    query_config = _coerce_config(config)

    started = time.perf_counter()
    results_by_provider: dict[str, dict[str, Any]] = {}

    if len(wanted) == 1:
        provider = wanted[0]
        results_by_provider[provider] = _query_provider(
            provider, origin_pt, destination_pt, query_config
        )
    else:
        executor = ThreadPoolExecutor(
            max_workers=len(wanted), thread_name_prefix="g4-ext-route"
        )
        try:
            futures = {
                executor.submit(
                    _query_provider, provider, origin_pt, destination_pt, query_config
                ): provider
                for provider in wanted
            }
            pending = set(futures)
            # 每个请求本身有 timeout_s；这里再加 3 秒作为线程调度/退出的硬上限。
            deadline = time.monotonic() + query_config.timeout_s + 3.0
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    for future in list(pending):
                        provider = futures[future]
                        results_by_provider[provider] = _empty_provider_result(
                            provider,
                            STATUS_TIMEOUT,
                            f"等待超过 {query_config.timeout_s + 3.0:g} 秒仍未返回",
                        )
                    pending.clear()
                    break
                done, pending = wait(
                    pending, timeout=remaining, return_when=FIRST_COMPLETED
                )
                for future in done:
                    provider = futures[future]
                    try:
                        results_by_provider[provider] = future.result()
                    except Exception as exc:  # 理论上 _query_provider 不会抛
                        results_by_provider[provider] = _empty_provider_result(
                            provider,
                            STATUS_SERVICE_ERROR,
                            f"查询线程异常：{type(exc).__name__}: {exc}",
                        )
        finally:
            # 不等待可能仍在 socket 超时中的线程，避免拖慢另一个平台的结果返回。
            executor.shutdown(wait=False, cancel_futures=True)

    ordered_results = [
        results_by_provider.get(provider)
        or _empty_provider_result(
            provider, STATUS_SERVICE_ERROR, "内部错误：未生成该平台结果"
        )
        for provider in wanted
    ]

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "schema_version": 1,
        "coordinate_system": "WGS84",
        "coordinate_order": "lon,lat",
        "origin": {"lon": origin_pt[0], "lat": origin_pt[1]},
        "destination": {"lon": destination_pt[0], "lat": destination_pt[1]},
        "queried_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "elapsed_ms": round(elapsed_ms, 1),
        "results": ordered_results,
    }


# ---------------------------------------------------------------------------
# OD 表读取（批量联调用，查询函数不依赖）
# ---------------------------------------------------------------------------


def _pick(row: Mapping[str, Any], keys: Iterable[str]) -> str | None:
    for key in keys:
        if key in row:
            value = row.get(key)
            if value is not None and str(value).strip() != "":
                return str(value).strip()
    return None


def _parse_point_text(text: str) -> tuple[float, float]:
    parts = [item.strip() for item in re.split(r"[,;]", text) if item.strip()]
    if len(parts) != 2:
        raise ValueError(f"坐标文本必须为 'lon,lat'：{text!r}")
    return float(parts[0]), float(parts[1])


def read_od_table(
    path: str | Path,
    *,
    skip_invalid: bool = False,
    warnings: list[str] | None = None,
    only_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """读取 A5 OD 核验 CSV，返回统一记录列表。

    兼容当前文件 ``A5_15组OD新一轮核验.csv`` 的列名，也兼容
    ``14组OD_双引擎请求明细.csv`` 中合并的起终点列。
    仅用于联调/回归；:func:`query_routes` 不需要 OD 编号。

    ``skip_invalid=True`` 时跳过缺坐标/坐标非法的行（例如尚未准备的 OD-15），
    跳过原因写入 ``warnings``（若提供）。默认严格：遇到坏行直接报错。
    ``only_ids`` 可只解析指定编号，避免无关的坏行影响单组联调。
    """

    csv_path = Path(path)
    if not csv_path.is_file():
        raise FileNotFoundError(f"OD 表不存在：{csv_path}")
    if warnings is None:
        warnings = []
    wanted_ids = (
        {str(item).strip() for item in only_ids} if only_ids is not None else None
    )
    if wanted_ids is not None and not wanted_ids:
        raise ValueError("only_ids 不能为空")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"OD 表没有表头：{csv_path}")
        od_id_key = next((key for key in _OD_ID_KEYS if key in reader.fieldnames), None)
        if od_id_key is None:
            raise ValueError(f"OD 表缺少编号列（支持 {_OD_ID_KEYS}）：{csv_path}")

        records: list[dict[str, Any]] = []
        for row_number, row in enumerate(reader, start=2):
            od_id = str(row.get(od_id_key, "")).strip()
            if not od_id:
                continue  # 允许尾部空行
            if wanted_ids is not None and od_id not in wanted_ids:
                continue
            try:
                start_lon = _pick(row, _OD_START_LON_KEYS)
                start_lat = _pick(row, _OD_START_LAT_KEYS)
                end_lon = _pick(row, _OD_END_LON_KEYS)
                end_lat = _pick(row, _OD_END_LAT_KEYS)
                if start_lon and start_lat:
                    origin = (float(start_lon), float(start_lat))
                else:
                    point_text = _pick(row, _OD_START_POINT_KEYS)
                    if not point_text:
                        raise ValueError("缺少起点经纬度列")
                    origin = _parse_point_text(point_text)

                if end_lon and end_lat:
                    destination = (float(end_lon), float(end_lat))
                else:
                    point_text = _pick(row, _OD_END_POINT_KEYS)
                    if not point_text:
                        raise ValueError("缺少终点经纬度列")
                    destination = _parse_point_text(point_text)
            except (TypeError, ValueError) as exc:
                message = f"{csv_path} 第 {row_number} 行（{od_id}）坐标无效：{exc}"
                if skip_invalid:
                    warnings.append(f"已跳过 {message}")
                    continue
                raise ValueError(message) from exc

            records.append(
                {
                    "id": od_id,
                    "scene": _pick(row, _OD_SCENE_KEYS) or "",
                    "start_name": _pick(row, _OD_START_NAME_KEYS) or "",
                    "end_name": _pick(row, _OD_END_NAME_KEYS) or "",
                    "origin": origin,
                    "destination": destination,
                }
            )

    if not records:
        raise ValueError(f"OD 表没有有效记录：{csv_path}")
    return records


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cli_point(text: str) -> tuple[float, float]:
    try:
        return _parse_point_text(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _write_json(path: str | Path, payload: Any, compact: bool = False) -> Path:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        if compact:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return output


def _print_summary(envelope: Mapping[str, Any], label: str = "") -> None:
    prefix = f"{label} " if label else ""
    for result in envelope.get("results", []):
        distance = result.get("distance_m")
        duration = result.get("duration_s")
        distance_text = f"{distance:.1f} m" if isinstance(distance, (int, float)) else "--"
        duration_text = f"{duration:.1f} s" if isinstance(duration, (int, float)) else "--"
        error = result.get("error") or ""
        print(
            f"{prefix}{result.get('provider')}: {result.get('status')} | "
            f"{distance_text} | {duration_text}"
            + (f" | {error}" if error else ""),
            file=sys.stderr,
        )


def _envelope_has_success(envelope: Mapping[str, Any]) -> bool:
    return any(
        result.get("status") == STATUS_OK for result in envelope.get("results", [])
    )


def _safe_filename(value: str, fallback: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return name or fallback


def _batch_summary_rows(queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for envelope in queries:
        od = envelope.get("od") or {}
        for result in envelope.get("results", []):
            rows.append(
                {
                    "od_id": od.get("id", ""),
                    "scene": od.get("scene", ""),
                    "start_name": od.get("start_name", ""),
                    "end_name": od.get("end_name", ""),
                    "provider": result.get("provider", ""),
                    "status": result.get("status", ""),
                    "distance_m": result.get("distance_m", ""),
                    "duration_s": result.get("duration_s", ""),
                    "api_elapsed_ms": (result.get("meta") or {}).get("elapsed_ms", ""),
                    "error": result.get("error") or "",
                }
            )
    return rows


def _write_batch_summary_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    columns = [
        "od_id",
        "scene",
        "start_name",
        "end_name",
        "provider",
        "status",
        "distance_m",
        "duration_s",
        "api_elapsed_ms",
        "error",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "G4/A5 外部路线查询：OSRM + Valhalla，统一为 WGS84 GeoJSON、米、秒。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python external_routes.py --origin \"113.9333111,22.5322872\" "
            "--destination \"113.9452755,22.5231443\" --out result.json\n"
            "  python external_routes.py --od-csv \"..\\OD预筛\\A5_15组OD新一轮核验.csv\" "
            "--od-id OD-01 --out OD-01.json\n"
            "  python external_routes.py --od-csv \"..\\OD预筛\\A5_15组OD新一轮核验.csv\" "
            "--all --out-dir regression_output --interval 2\n"
        ),
    )
    parser.add_argument("--origin", type=_cli_point, help="起点 WGS84，格式 lon,lat")
    parser.add_argument("--destination", type=_cli_point, help="终点 WGS84，格式 lon,lat")
    parser.add_argument(
        "--providers",
        default="both",
        help="osrm、valhalla、both 或逗号分隔组合（默认 both）",
    )
    parser.add_argument("--timeout", type=float, default=None, help="单平台超时秒数")
    parser.add_argument("--osrm-url", default=None, help="OSRM 服务根地址或 .../route/v1/driving")
    parser.add_argument("--valhalla-url", default=None, help="Valhalla 完整 /route 地址")
    parser.add_argument("--out", default=None, help="单个查询或批量汇总 JSON 输出路径")
    parser.add_argument("--out-dir", default=None, help="批量模式每组建模 JSON 的输出目录")
    parser.add_argument("--od-csv", default=None, help="A5 OD 核验 CSV（批量/回归）")
    parser.add_argument("--od-id", default=None, help="只跑 OD 表中的某一组，例如 OD-01")
    parser.add_argument("--all", action="store_true", help="跑 OD 表全部记录")
    parser.add_argument(
        "--skip-invalid",
        action="store_true",
        help="批量时跳过缺坐标/坐标非法的行（如尚未准备的 OD-15），并在 stderr 提示",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="批量模式每组之间的等待秒数（默认 1.0，保护公开演示服务）",
    )
    parser.add_argument("--compact", action="store_true", help="输出紧凑 JSON")
    parser.add_argument("--debug", action="store_true", help="异常时打印完整堆栈")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _run_batch(
    args: argparse.Namespace,
    config: ExternalRouteConfig,
) -> int:
    warnings: list[str] = []
    records = read_od_table(
        args.od_csv,
        skip_invalid=args.skip_invalid,
        warnings=warnings,
        only_ids=[args.od_id] if args.od_id else None,
    )
    for warning in warnings:
        print(f"提示：{warning}", file=sys.stderr)
    if args.od_id:
        wanted_id = str(args.od_id).strip()
        records = [record for record in records if record["id"] == wanted_id]
        if not records:
            raise ValueError(f"OD 表中没有编号 {wanted_id!r}")
    elif not args.all:
        raise ValueError("使用 --od-csv 时必须再给 --od-id 或 --all")

    out_dir = Path(args.out_dir or "external_routes_output")

    # 单组模式：--out 直接写这一组的 envelope，便于前端单组联调。
    if args.od_id:
        record = records[0]
        envelope = query_routes(
            record["origin"],
            record["destination"],
            providers=args.providers,
            config=config,
        )
        envelope["od"] = {
            "id": record["id"],
            "scene": record["scene"],
            "start_name": record["start_name"],
            "end_name": record["end_name"],
        }
        target = (
            Path(args.out)
            if args.out
            else out_dir / f"{_safe_filename(record['id'], 'od')}.json"
        )
        _write_json(target, envelope, compact=args.compact)
        print(f"已写入：{target}", file=sys.stderr)
        _print_summary(envelope, label=record["id"])
        return 0 if _envelope_has_success(envelope) else 2

    out_dir.mkdir(parents=True, exist_ok=True)

    queries: list[dict[str, Any]] = []
    all_have_success = True
    for index, record in enumerate(records):
        envelope = query_routes(
            record["origin"],
            record["destination"],
            providers=args.providers,
            config=config,
        )
        envelope["od"] = {
            "id": record["id"],
            "scene": record["scene"],
            "start_name": record["start_name"],
            "end_name": record["end_name"],
        }
        queries.append(envelope)
        if not _envelope_has_success(envelope):
            all_have_success = False

        target = out_dir / f"{_safe_filename(record['id'], f'od_{index + 1:02d}')}.json"
        _write_json(target, envelope, compact=args.compact)
        _print_summary(envelope, label=f"{record['id']}")

        if index < len(records) - 1 and args.interval > 0:
            time.sleep(args.interval)

    combined = {
        "schema_version": 1,
        "data_kind": "live_query",
        "coordinate_system": "WGS84",
        "coordinate_order": "lon,lat",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "providers": _normalize_providers(args.providers),
        "query_count": len(queries),
        "queries": queries,
    }
    combined_path = Path(args.out) if args.out else out_dir / "batch_external_routes.json"
    _write_json(combined_path, combined, compact=args.compact)
    summary_path = out_dir / "batch_summary.csv"
    _write_batch_summary_csv(summary_path, _batch_summary_rows(queries))

    success_count = sum(1 for query in queries if _envelope_has_success(query))
    print(
        f"批量完成：{success_count}/{len(queries)} 组至少一个平台成功；"
        f"合并 JSON：{combined_path}；摘要 CSV：{summary_path}",
        file=sys.stderr,
    )
    if all_have_success:
        return 0
    return 1 if success_count else 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        base_config = ExternalRouteConfig.from_env()
        overrides: dict[str, Any] = {}
        if args.timeout is not None:
            overrides["timeout_s"] = args.timeout
        if args.osrm_url:
            overrides["osrm_base_url"] = args.osrm_url
        if args.valhalla_url:
            overrides["valhalla_route_url"] = args.valhalla_url
        config = replace(base_config, **overrides) if overrides else base_config

        if args.od_csv:
            return _run_batch(args, config)

        if args.origin is None or args.destination is None:
            parser.error("单个查询需要同时提供 --origin 与 --destination")
        if args.all or args.od_id:
            parser.error("--all / --od-id 只能与 --od-csv 一起使用")

        envelope = query_routes(
            args.origin,
            args.destination,
            providers=args.providers,
            config=config,
        )
        if args.out:
            output = _write_json(args.out, envelope, compact=args.compact)
            print(f"已写入：{output}", file=sys.stderr)
        else:
            if args.compact:
                print(
                    json.dumps(
                        envelope, ensure_ascii=False, separators=(",", ":")
                    )
                )
            else:
                print(json.dumps(envelope, ensure_ascii=False, indent=2))
        _print_summary(envelope)
        return 0 if _envelope_has_success(envelope) else 2
    except (ValueError, TypeError, FileNotFoundError) as exc:
        if args.debug:
            raise
        print(f"错误：{exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130


def _cli() -> int:
    # Windows 控制台/重定向时尽量使用 UTF-8，避免中文错误信息乱码。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError, OSError):
            pass
    return main()


if __name__ == "__main__":
    raise SystemExit(_cli())
