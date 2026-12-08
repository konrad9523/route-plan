"""Request-scoped alternative-route generation on top of the A3 A* backend."""

from __future__ import annotations

from datetime import datetime
import math
from typing import Iterable

import numpy as np

from .route_cost_model import (
    ENERGY_MODEL, build_cost_weights, build_edge_mask, build_elapsed_times,
    normalize_vehicle,
)


PROFILE_LABELS = {
    "fastest": "最快",
    "shortest": "最短",
    "signals": "少红绿灯",
    "efficient": "省能耗",
    "scenic": "风景偏好",
    "charging": "充电站偏好",
}
CORE_OBJECTIVE_PROFILES = ("fastest", "shortest", "signals", "scenic")
OBJECTIVE_UNITS = {"shortest": "m", "efficient": "kWh"}
# Dual-budget objective selection (see A2_算法测试与优化/多路径算法设计方案_v2.md).
# Specialised routes must stay inside both the time budget (relative to the
# fastest baseline) and the distance budget (relative to the shortest
# baseline).  When nothing inside the budget beats the fastest route on the
# target metric by at least ``OBJECTIVE_MIN_GAIN``, the fastest route itself is
# returned with an explicit reason.
OBJECTIVE_TIME_CAP = {"signals": 0.20, "scenic": 0.30}
OBJECTIVE_DISTANCE_CAP = {"signals": 0.30, "scenic": 0.30}
# Minimum improvement for a specialised route to be worth returning.  One
# traffic light costs about 30 s of waiting, and the detour needed to save one
# light costs roughly the same driving time, so one-light "improvements" are
# noise rather than a useful route.
OBJECTIVE_MIN_GAIN = {"signals": 2, "scenic": 2}
SIGNAL_CANDIDATE_WEIGHTS_S = (10.0, 40.0, 120.0, 240.0)
SCENIC_CANDIDATE_WEIGHTS = (0.2, 0.5, 1.2, 2.0)
BISECTION_STEPS = {"signals": 2, "scenic": 1}
# Soft congestion preference: penalise congested/event-delayed edges in the
# search cost, and cap how much a measured speed may slow the reported time.
CONGESTION_PENALTY_FACTOR = 1.35
OBSERVED_SLOWDOWN_CAP = 1.5
TOLL_VALUES = {"yes", "true", "1"}
MAX_TRAFFIC_EVENTS = 20_000
BLOCKED_WEIGHT = 1.0e15


class NoRouteError(ValueError):
    """The request is valid, but no route satisfies the graph/constraints."""


def _parse_departure_time(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError("departure_time 必须是 ISO 8601 时间") from error


def _minute_of_day(value: str) -> int:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"无效时间段端点：{value}")
    hour, minute = int(parts[0]), int(parts[1])
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(f"无效时间段端点：{value}")
    return hour * 60 + minute


def _event_is_active(event: dict, departure: datetime | None) -> bool:
    day_type = str(event.get("day_type") or "").strip().lower()
    time_slot = str(event.get("time_slot") or "").strip()
    if not day_type and not time_slot:
        return True
    if departure is None:
        return False
    if day_type:
        expected = "weekend" if departure.weekday() >= 5 else "weekday"
        aliases = {"工作日": "weekday", "周末": "weekend"}
        if aliases.get(day_type, day_type) != expected:
            return False
    if not time_slot:
        return True
    separator = "-" if "-" in time_slot else "~" if "~" in time_slot else None
    if separator is None:
        raise ValueError(f"time_slot 必须形如 07:00-09:00：{time_slot}")
    start_text, end_text = time_slot.split(separator, 1)
    start, end = _minute_of_day(start_text), _minute_of_day(end_text)
    current = departure.hour * 60 + departure.minute
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def _traffic_arrays(backend, events: Iterable[dict], departure: datetime | None) -> dict:
    event_list = list(events)
    if len(event_list) > MAX_TRAFFIC_EVENTS:
        raise ValueError(f"traffic_events 最多允许 {MAX_TRAFFIC_EVENTS} 条")
    edge_count = len(backend.edge_ids)
    factors = np.ones(edge_count, dtype=np.float64)
    speed_overrides = np.zeros(edge_count, dtype=np.float64)
    closed = np.zeros(edge_count, dtype=np.bool_)
    delayed = np.zeros(edge_count, dtype=np.bool_)
    event_affected = np.zeros(edge_count, dtype=np.bool_)
    active_count = 0
    unknown_edge_ids: list[int] = []
    for raw_event in event_list:
        if not isinstance(raw_event, dict):
            raise ValueError("traffic_events 中的每一项必须是对象")
        if not _event_is_active(raw_event, departure):
            continue
        try:
            edge_id = int(raw_event["edge_id"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("交通事件缺少有效 edge_id") from error
        position = backend.edge_position_by_id.get(edge_id)
        if position is None:
            if len(unknown_edge_ids) < 20:
                unknown_edge_ids.append(edge_id)
            continue
        factor = float(raw_event.get("travel_time_factor", 1.0))
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError("travel_time_factor 必须是有限正数")
        speed = float(raw_event.get("speed_kmh", 0.0) or 0.0)
        if not math.isfinite(speed) or speed < 0:
            raise ValueError("speed_kmh 必须是有限非负数")
        factors[position] *= factor
        if speed > 0:
            speed_overrides[position] = speed
        if factor != 1.0 or speed > 0:
            event_affected[position] = True
        if factor > 1.0 or (speed > 0 and speed < float(backend.speed_kph[position])):
            delayed[position] = True
        closed[position] |= bool(raw_event.get("closed"))
        active_count += 1
    return {
        "travel_time_factors": factors,
        "speed_overrides_kph": speed_overrides,
        "closed": closed,
        "delayed": delayed,
        "event_affected": event_affected,
        "active_count": active_count,
        "unknown_edge_ids": unknown_edge_ids,
        "has_speed_overrides": bool(np.any(speed_overrides > 0)),
    }


def build_request_snapshot(
    backend,
    profile: str,
    *,
    departure_time: object = None,
    traffic_slot: str | None = None,
    traffic_events: Iterable[dict] = (),
    avoid_highway: bool = False,
    avoid_toll: bool = False,
    avoid_traffic: bool = False,
    hard_avoid_traffic: bool = False,
    use_observed_speed: bool = False,
    prefer_scenic: bool = False,
    prefer_charging: bool = False,
    charging_bias: bool | None = None,
    signal_count_penalty_s: float | None = None,
    scenic_discount_per_poi: float | None = None,
    vehicle: dict | None = None,
) -> dict:
    departure = _parse_departure_time(departure_time)
    vehicle_params = normalize_vehicle(vehicle)
    traffic = _traffic_arrays(backend, traffic_events, departure)
    # ``avoid_traffic`` must not switch every observed edge to its measured
    # speed: observed speeds cover only 2.6%~8.5% of edges and would silently
    # reshape the whole route.  It now penalises congested/event-delayed edges
    # only (see below); explicit ``use_observed_speed`` still switches the
    # whole snapshot.
    use_observed_speed = bool(use_observed_speed)
    observed_speeds = backend.observed_speed_kph
    observed_points = backend.observed_speed_points
    if traffic_slot:
        observed_speeds, observed_points = backend.slot_speeds(str(traffic_slot))
        use_observed_speed = True
    elapsed = build_elapsed_times(
        distance_m=backend.distances_m,
        base_travel_time_s=backend.travel_times_s,
        observed_speed_kph=observed_speeds,
        observed_speed_points=observed_points,
        use_observed_speed=use_observed_speed,
        speed_overrides_kph=traffic["speed_overrides_kph"],
        travel_time_factors=traffic["travel_time_factors"],
    )
    congested_mask = backend.observed_congested | traffic["delayed"]
    cost_time = elapsed
    congestion_penalty_applied = False
    if avoid_traffic and not hard_avoid_traffic:
        cost_time = elapsed.copy()
        congested_observed = (
            congested_mask
            & (backend.observed_speed_points > 0)
            & (backend.observed_speed_kph > 0)
            & ~traffic["event_affected"]
        )
        if np.any(congested_observed):
            observed_time = backend.distances_m * 3.6 / np.maximum(
                backend.observed_speed_kph, 0.1,
            )
            capped = np.minimum(
                observed_time, backend.travel_times_s * OBSERVED_SLOWDOWN_CAP,
            )
            elapsed[congested_observed] = capped[congested_observed]
            cost_time = elapsed.copy()
        if np.any(congested_mask):
            cost_time[congested_mask] *= CONGESTION_PENALTY_FACTOR
            congestion_penalty_applied = True
    effective_charging = (
        bool(prefer_charging) if charging_bias is None else bool(charging_bias)
    )
    weights = build_cost_weights(
        profile,
        distance_m=backend.distances_m,
        travel_time_s=cost_time,
        signal_wait_s=backend.signal_wait_s,
        speed_kph=backend.speed_kph,
        elevation_gain_m=backend.elevation_gain_m,
        elevation_loss_m=getattr(backend, "elevation_loss_m", None),
        elevation_quality_ok=getattr(backend, "elevation_quality_ok", None),
        scenic_count=backend.scenic_counts,
        charging_count=backend.charging_counts,
        observed_speed_kph=backend.observed_speed_kph,
        observed_speed_points=backend.observed_speed_points,
        use_observed_speed=False,
        prefer_scenic=prefer_scenic,
        prefer_charging=effective_charging,
        signal_count=backend.signal_counts,
        signal_count_penalty_s=signal_count_penalty_s,
        scenic_discount_per_poi=scenic_discount_per_poi,
        vehicle=vehicle_params,
    )
    allowed = build_edge_mask(
        backend.highway_forbidden,
        congested_mask,
        avoid_highway=avoid_highway,
        # Congestion is a soft preference by default: congested edges are
        # penalised in ``cost_time``.  Complete exclusion is opt-in.
        avoid_traffic=hard_avoid_traffic,
        toll_forbidden=backend.toll_forbidden,
        avoid_toll=avoid_toll,
        request_closed=traffic["closed"],
    )
    source = "base_speed_estimate"
    if use_observed_speed:
        source = "observed_speed_snapshot"
    if traffic_slot:
        source = f"a1_slot:{traffic_slot}"
    if traffic["has_speed_overrides"]:
        source = "time_slot_or_event_speed"
    if traffic["active_count"] and not traffic["has_speed_overrides"]:
        source = "traffic_event_factor"
    return {
        "weights": weights,
        "elapsed_time_s": elapsed,
        "congested_mask": congested_mask,
        "congestion_ratio_basis": "a1_observed_status+active_events" if np.any(traffic["delayed"]) else "a1_observed_status",
        "allowed": allowed,
        "departure_time": departure.isoformat() if departure else None,
        "traffic_data_source": source,
        "active_traffic_events": traffic["active_count"],
        "unknown_traffic_edge_ids": traffic["unknown_edge_ids"],
        "traffic_preference": "hard" if hard_avoid_traffic else "soft" if avoid_traffic else "off",
        "congestion_penalty_applied": congestion_penalty_applied,
        "vehicle": vehicle_params,
    }


def _path_positions(backend, edge_ids: Iterable[int]) -> list[int]:
    positions = []
    for edge_id in edge_ids:
        position = backend.edge_position_by_id.get(int(edge_id))
        if position is None:
            raise ValueError(f"路线返回了未知 edge_id：{edge_id}")
        positions.append(position)
    return positions


def _overlap_ratio(backend, left: list[int], right: list[int]) -> float:
    left_positions = _path_positions(backend, left)
    right_positions = _path_positions(backend, right)
    left_lengths = {int(backend.edge_ids[p]): float(backend.distances_m[p]) for p in left_positions}
    right_lengths = {int(backend.edge_ids[p]): float(backend.distances_m[p]) for p in right_positions}
    denominator = min(sum(left_lengths.values()), sum(right_lengths.values()))
    if denominator <= 0:
        return 0.0
    shared = set(left_lengths).intersection(right_lengths)
    shared_length = sum(min(left_lengths[e], right_lengths[e]) for e in shared)
    return shared_length / denominator


def _enrich_candidate(backend, result: dict, snapshot: dict, profile: str) -> dict:
    positions = _path_positions(backend, result["edge_ids"])
    route_positions = np.asarray(positions, dtype=np.int64)
    edge_count = len(positions)
    zeros = np.zeros(edge_count, dtype=np.float64)
    elevation_gain = np.asarray(backend.elevation_gain_m[route_positions], dtype=np.float64)
    elevation_loss_source = getattr(backend, "elevation_loss_m", None)
    elevation_loss = (
        np.asarray(elevation_loss_source[route_positions], dtype=np.float64)
        if elevation_loss_source is not None else zeros
    )
    quality_source = getattr(backend, "elevation_quality_ok", None)
    terrain_quality = (
        np.asarray(quality_source[route_positions], dtype=np.bool_)
        if quality_source is not None else np.ones(edge_count, dtype=np.bool_)
    )
    energy_kwh = build_cost_weights(
        "efficient",
        distance_m=backend.distances_m[route_positions],
        travel_time_s=backend.travel_times_s[route_positions],
        signal_wait_s=backend.signal_wait_s[route_positions],
        speed_kph=backend.speed_kph[route_positions],
        elevation_gain_m=elevation_gain,
        elevation_loss_m=elevation_loss,
        elevation_quality_ok=terrain_quality,
        scenic_count=backend.scenic_counts[route_positions],
        charging_count=backend.charging_counts[route_positions],
        observed_speed_kph=backend.observed_speed_kph[route_positions],
        observed_speed_points=backend.observed_speed_points[route_positions],
        vehicle=snapshot.get("vehicle"),
    )
    flat_energy_kwh = build_cost_weights(
        "efficient",
        distance_m=backend.distances_m[route_positions],
        travel_time_s=backend.travel_times_s[route_positions],
        signal_wait_s=backend.signal_wait_s[route_positions],
        speed_kph=backend.speed_kph[route_positions],
        elevation_gain_m=np.zeros_like(elevation_gain),
        elevation_loss_m=np.zeros_like(elevation_loss),
        elevation_quality_ok=np.ones_like(terrain_quality),
        scenic_count=backend.scenic_counts[route_positions],
        charging_count=backend.charging_counts[route_positions],
        observed_speed_kph=backend.observed_speed_kph[route_positions],
        observed_speed_points=backend.observed_speed_points[route_positions],
        vehicle=snapshot.get("vehicle"),
    )
    source_edges = result.get("edges", [])
    fallback_grades = (
        (elevation_gain - elevation_loss)
        / np.maximum(backend.distances_m[route_positions], 0.001)
        * 100.0
    )
    # Detailed terrain values are queried only for the selected route.  Keeping
    # them out of the full-graph arrays materially reduces Guangdong peak RAM.
    grades = np.asarray([
        float(source_edges[index].get("grade_pct", fallback_grades[index]))
        if index < len(source_edges) else float(fallback_grades[index])
        for index in range(edge_count)
    ], dtype=np.float64)
    max_gradients = np.asarray([
        float(source_edges[index].get("max_gradient_pct", abs(grades[index])))
        if index < len(source_edges) else abs(float(grades[index]))
        for index in range(edge_count)
    ], dtype=np.float64)
    edges = []
    scenic_link_data_available = any(
        edge.get("scenic_poi_ids") or edge.get("scenic_v3_poi_ids")
        for edge in source_edges
    )
    scenic_poi_ids: set[str] = set()
    scenic_data_sources: set[str] = set()
    scenic_exposure_distance_m = 0.0
    scenic_core_total = 0
    scenic_extra_total = 0
    scenic_amap_total = 0
    scenic_unknown_count = 0
    charging_amap_total = 0
    charging_v3_ids: set[str] = set()
    for route_index, (edge, position) in enumerate(zip(result.get("edges", []), positions)):
        item = dict(edge)
        linked_scenic_ids = [str(poi_id) for poi_id in item.pop("scenic_poi_ids", [])]
        v3_scenic_ids = [str(poi_id) for poi_id in item.pop("scenic_v3_poi_ids", [])]
        v3_charging_ids = [str(poi_id) for poi_id in item.pop("charging_v3_poi_ids", [])]
        charging_v3_ids.update(v3_charging_ids)
        scenic_source = item.pop("scenic_poi_source", None)
        if scenic_source:
            scenic_data_sources.add(str(scenic_source))
        if v3_scenic_ids:
            scenic_data_sources.add("v3_scenic_poi_ids")
        if int(item.get("scenic_amap_count") or 0) > 0:
            scenic_data_sources.add("scenic_count_amap")
        scenic_poi_ids.update(linked_scenic_ids)
        scenic_poi_ids.update(v3_scenic_ids)
        edge_poi_count = int(backend.scenic_counts[position])
        edge_poi_ids = set(linked_scenic_ids) | set(v3_scenic_ids)
        if edge_poi_count > len(edge_poi_ids):
            scenic_unknown_count += edge_poi_count - len(edge_poi_ids)
        scenic_core_total += int(item.get("scenic_core_count") or 0)
        scenic_extra_total += int(item.get("scenic_extra_count") or 0)
        scenic_amap_total += int(item.get("scenic_amap_count") or 0)
        charging_amap_total += int(item.get("charging_amap_count") or 0)
        if linked_scenic_ids or v3_scenic_ids or backend.scenic_counts[position] > 0:
            scenic_exposure_distance_m += float(backend.distances_m[position])
        base_travel_time_s = float(backend.travel_times_s[position])
        effective_travel_time_s = float(snapshot["elapsed_time_s"][position])
        signal_wait_s = float(backend.signal_wait_s[position])
        item["effective_travel_time_s"] = round(effective_travel_time_s, 6)
        item["estimated_time_s"] = round(effective_travel_time_s + signal_wait_s, 6)
        item["traffic_delay_s"] = round(max(0.0, effective_travel_time_s - base_travel_time_s), 6)
        item["elevation_gain_m"] = round(float(elevation_gain[route_index]), 3)
        item["elevation_loss_m"] = round(float(elevation_loss[route_index]), 3)
        item["grade_pct"] = round(float(grades[route_index]), 4)
        item["max_gradient_pct"] = round(float(max_gradients[route_index]), 4)
        item["terrain_quality_ok"] = bool(terrain_quality[route_index])
        item["estimated_energy_kwh"] = round(float(energy_kwh[route_index]), 6)
        item["objective_cost"] = round(float(snapshot["weights"][position]), 6)
        edges.append(item)
    distance_m = sum(float(backend.distances_m[position]) for position in positions)
    def distance_ratio(mask) -> float:
        if distance_m <= 0:
            return 0.0
        covered_m = sum(
            float(backend.distances_m[position])
            for position in positions if bool(mask[position])
        )
        return round(covered_m / distance_m, 6)

    estimated_time_s = sum(
        float(snapshot["elapsed_time_s"][position] + backend.signal_wait_s[position])
        for position in positions
    )
    scenic_count_raw = int(sum(backend.scenic_counts[position] for position in positions))
    scenic_unique_poi_count = (
        len(scenic_poi_ids) + scenic_unknown_count
        if scenic_link_data_available else scenic_count_raw
    )
    objective_cost = sum(float(snapshot["weights"][position]) for position in positions)
    signal_ids: set[str] = set()
    unknown_signal_count = 0
    for edge, position in zip(edges, positions):
        ids = edge.get("signal_ids")
        if ids is None:
            unknown_signal_count += int(backend.signal_counts[position])
        else:
            signal_ids.update(str(signal_id) for signal_id in ids)
    unique_signal_count = len(signal_ids) + unknown_signal_count
    raw_signal_count = int(sum(backend.signal_counts[position] for position in positions))
    distance_since_charge = 0.0
    charging_gaps_m: list[float] = []
    for position in positions:
        distance_since_charge += float(backend.distances_m[position])
        if backend.charging_counts[position] > 0:
            charging_gaps_m.append(distance_since_charge)
            distance_since_charge = 0.0
    charging_gaps_m.append(distance_since_charge)
    route_geometry: list[dict[str, float]] = []
    for edge in edges:
        for point in edge.get("geometry", []):
            normalized = {"lat": float(point["lat"]), "lon": float(point["lon"])}
            if not route_geometry or normalized != route_geometry[-1]:
                route_geometry.append(normalized)
    valid_distance_m = sum(
        float(backend.distances_m[position])
        for route_index, position in enumerate(positions) if bool(terrain_quality[route_index])
    )
    charging_loader = getattr(backend, "charging_stops", None)
    charging_stops = charging_loader(result["edge_ids"]) if callable(charging_loader) else []
    return {
        **result,
        "edges": edges,
        "distance_m": round(distance_m, 3),
        "highway_distance_ratio": distance_ratio(backend.highway_forbidden),
        "toll_distance_ratio": distance_ratio(backend.toll_forbidden),
        "congested_distance_ratio": distance_ratio(snapshot["congested_mask"]),
        "congestion_ratio_basis": snapshot["congestion_ratio_basis"],
        "estimated_time_s": round(estimated_time_s, 3),
        "estimated_energy_kwh": round(float(np.sum(energy_kwh)), 6),
        "estimated_energy_flat_kwh": round(float(np.sum(flat_energy_kwh)), 6),
        "terrain_energy_delta_kwh": round(float(np.sum(energy_kwh - flat_energy_kwh)), 6),
        "energy_per_km": round(float(np.sum(energy_kwh)) / (distance_m / 1000.0), 6) if distance_m > 0 else 0.0,
        "energy_per_100km": round(float(np.sum(energy_kwh)) / (distance_m / 1000.0) * 100.0, 6) if distance_m > 0 else 0.0,
        "vehicle": snapshot.get("vehicle"),
        "battery_capacity_kwh": float((snapshot.get("vehicle") or {}).get("battery_capacity_kwh", 60.0)),
        "battery_percent_used": round(
            float(np.sum(energy_kwh)) / max(1e-9, float((snapshot.get("vehicle") or {}).get("battery_capacity_kwh", 60.0))) * 100.0, 4,
        ),
        "estimated_range_km": round(
            float((snapshot.get("vehicle") or {}).get("battery_capacity_kwh", 60.0))
            / max(1e-9, float(np.sum(energy_kwh)) / max(1e-9, distance_m / 1000.0)), 3,
        ) if distance_m > 0 and np.sum(energy_kwh) > 0 else 0.0,
        "elevation_gain_m": round(float(np.sum(np.where(terrain_quality, elevation_gain, 0.0))), 3),
        "elevation_loss_m": round(float(np.sum(np.where(terrain_quality, elevation_loss, 0.0))), 3),
        "max_gradient_pct": round(float(np.max(np.where(terrain_quality, max_gradients, 0.0), initial=0.0)), 4),
        "terrain_coverage_ratio": round(valid_distance_m / distance_m, 6) if distance_m > 0 else 0.0,
        "energy_model": ENERGY_MODEL,
        "geometry": route_geometry,
        "geometry_crs": "EPSG:4326",
        "objective_cost": round(objective_cost, 6),
        "objective_unit": OBJECTIVE_UNITS.get(profile, "s"),
        "signal_count": unique_signal_count,
        "signal_count_raw": raw_signal_count,
        # Keep the legacy sum for API compatibility, but use the route-level
        # deduplicated POI metric for objective selection and evaluation.
        "scenic_count": scenic_count_raw,
        "scenic_count_raw": scenic_count_raw,
        "scenic_unique_poi_count": scenic_unique_poi_count,
        "scenic_id_count": len(scenic_poi_ids),
        "scenic_unknown_count": scenic_unknown_count,
        "scenic_core_count": scenic_core_total,
        "scenic_extra_count": scenic_extra_total,
        "scenic_amap_count": scenic_amap_total,
        "scenic_exposure_distance_m": round(scenic_exposure_distance_m, 3),
        "scenic_exposure_ratio": round(
            scenic_exposure_distance_m / distance_m, 6,
        ) if distance_m > 0 else 0.0,
        "scenic_poi_per_km": round(
            scenic_unique_poi_count / (distance_m / 1000.0), 6,
        ) if distance_m > 0 else 0.0,
        "scenic_metric_basis": (
            "route_unique_linked_poi_candidates"
            if scenic_link_data_available else "legacy_edge_candidate_sum"
        ),
        "scenic_data_source": "+".join(sorted(scenic_data_sources)) or "edge_candidate_field",
        "charging_count": int(sum(backend.charging_counts[position] for position in positions)),
        "charging_unique_poi_count": len(charging_stops),
        "charging_v3_poi_count": len(charging_v3_ids),
        "charging_amap_count": charging_amap_total,
        "charging_stops": charging_stops,
        "max_charging_gap_m": round(max(charging_gaps_m, default=0.0), 3),
        "toll_edges": int(sum(backend.toll_forbidden[position] for position in positions)),
        "algorithm_used": "A*",
        "objective": profile,
        "profile_ids": [profile],
    }


def _attach_route_comparison(backend, candidate: dict, reference: dict, reference_id: str) -> None:
    reference_edges = {int(edge_id) for edge_id in reference.get("edge_ids", [])}
    unique_distance_m = sum(
        float(backend.distances_m[backend.edge_position_by_id[int(edge_id)]])
        for edge_id in candidate.get("edge_ids", []) if int(edge_id) not in reference_edges
    )
    candidate["comparison"] = {
        "reference_id": reference_id,
        "shared_distance_ratio": round(_overlap_ratio(backend, candidate["edge_ids"], reference["edge_ids"]), 6),
        "unique_distance_m": round(unique_distance_m, 3),
        "distance_delta_m": round(float(candidate["distance_m"]) - float(reference["distance_m"]), 3),
        "estimated_time_delta_s": round(float(candidate["estimated_time_s"]) - float(reference["estimated_time_s"]), 3),
        "signal_count_delta": int(candidate["signal_count"]) - int(reference["signal_count"]),
        "scenic_count_delta": int(candidate["scenic_count"]) - int(reference["scenic_count"]),
        "scenic_unique_poi_count_delta": (
            int(candidate.get("scenic_unique_poi_count", candidate["scenic_count"]))
            - int(reference.get("scenic_unique_poi_count", reference["scenic_count"]))
        ),
        "scenic_exposure_ratio_delta": round(
            float(candidate.get("scenic_exposure_ratio", 0.0))
            - float(reference.get("scenic_exposure_ratio", 0.0)), 6,
        ),
        "charging_count_delta": int(candidate["charging_count"]) - int(reference["charging_count"]),
        "estimated_energy_delta_kwh": round(
            float(candidate["estimated_energy_kwh"]) - float(reference["estimated_energy_kwh"]), 6
        ),
        "elevation_gain_delta_m": round(
            float(candidate["elevation_gain_m"]) - float(reference["elevation_gain_m"]), 3
        ),
    }


def _normalise_charging_options(
    *, require_charging: bool, vehicle_range_km: float | None,
    reserve_range_km: float,
) -> tuple[bool, float | None, float]:
    reserve = float(reserve_range_km or 0.0)
    if not math.isfinite(reserve) or reserve < 0:
        raise ValueError("reserve_range_km 必须是有限非负数")
    if vehicle_range_km in (None, ""):
        return bool(require_charging), None, reserve
    vehicle_range = float(vehicle_range_km)
    if not math.isfinite(vehicle_range) or vehicle_range <= 0:
        raise ValueError("vehicle_range_km 必须是有限正数")
    if reserve >= vehicle_range:
        raise ValueError("reserve_range_km 必须小于 vehicle_range_km")
    return bool(require_charging), vehicle_range, reserve


def _apply_charging_accessibility(
    candidate: dict, *, require_charging: bool,
    vehicle_range_km: float | None, reserve_range_km: float,
) -> bool:
    usable_range_m = None
    if vehicle_range_km is not None:
        usable_range_m = (vehicle_range_km - reserve_range_km) * 1000.0
    has_required_stop = not require_charging or candidate["charging_count"] > 0
    range_ok = usable_range_m is None or candidate["max_charging_gap_m"] <= usable_range_m
    accessible = has_required_stop and range_ok
    candidate["charging_accessibility"] = {
        "checked": bool(require_charging or usable_range_m is not None),
        "accessible": accessible,
        "require_stop": require_charging,
        "usable_range_m": round(usable_range_m, 3) if usable_range_m is not None else None,
        "max_gap_m": candidate["max_charging_gap_m"],
        "method": "edge_candidate_postcheck",
    }
    return accessible


def _plan_charging_waypoint(
    backend, start: str, target: str, *, profile: str, snapshot_options: dict,
    require_charging: bool, vehicle_range_km: float | None, reserve_range_km: float,
    session=None,
) -> dict | None:
    """Retry a failed charging route via one charging candidate near the trip midpoint."""
    if not require_charging and vehicle_range_km is None:
        return None
    try:
        start_lat, start_lon = backend.coordinates[str(start)]
        end_lat, end_lon = backend.coordinates[str(target)]
    except (KeyError, TypeError):
        return None
    mid_lat = (float(start_lat) + float(end_lat)) / 2.0
    mid_lon = (float(start_lon) + float(end_lon)) / 2.0
    candidates = backend.charging_candidates_near(
        mid_lat, mid_lon, radius_km=15.0, limit=6,
    )
    if not candidates:
        return None
    snapshot = build_request_snapshot(backend, profile, **snapshot_options)
    weights = np.where(snapshot["allowed"], snapshot["weights"], BLOCKED_WEIGHT)

    def attempt(active_session):
        for candidate_stop in candidates:
            for waypoint in {candidate_stop["from_node"], candidate_stop["to_node"]}:
                if str(waypoint) not in backend.node_index:
                    continue
                first = active_session.plan(start, str(waypoint), weights)
                if not first.get("path"):
                    continue
                second = active_session.plan(str(waypoint), target, weights)
                if not second.get("path"):
                    continue
                combined = {
                    "path": first["path"] + second["path"][1:],
                    "edge_ids": first["edge_ids"] + second["edge_ids"],
                    "edges": first.get("edges", []) + second.get("edges", []),
                    "cost": float(first.get("cost", 0.0)) + float(second.get("cost", 0.0)),
                    "expanded": int(first.get("expanded", 0)) + int(second.get("expanded", 0)),
                    "algorithm": "A*",
                    "snapshots": [],
                }
                route = _enrich_candidate(backend, combined, snapshot, profile)
                if _apply_charging_accessibility(
                    route, require_charging=require_charging,
                    vehicle_range_km=vehicle_range_km, reserve_range_km=reserve_range_km,
                ):
                    return route
        return None

    if session is not None:
        return attempt(session)
    with backend.request_astar_session(weights) as own_session:
        return attempt(own_session)


def _no_route_message(options: dict, *, charging_failed: bool = False) -> str:
    labels = []
    if options.get("avoid_highway"):
        labels.append("禁止高速")
    if options.get("avoid_toll"):
        labels.append("禁止收费道路")
    if options.get("hard_avoid_traffic"):
        labels.append("完全避开拥堵")
    if charging_failed:
        labels.append("充电可达性")
    if labels:
        return f"当前硬偏好组合无可行路线（{'、'.join(labels)}），请放宽至少一项约束"
    return "当前路网和偏好条件下没有找到可行路径"


def plan_alternative_routes(
    backend,
    start: str,
    target: str,
    *,
    profile: str = "fastest",
    algorithm: str = "A*",
    route_count: int = 3,
    max_share_factor: float = 0.60,
    max_weight_factor: float = 1.40,
    edge_penalty_factor: float = 1.35,
    max_attempts: int = 12,
    capture_snapshots: bool = False,
    require_charging: bool = False,
    vehicle_range_km: float | None = None,
    reserve_range_km: float = 0.0,
    **snapshot_options,
) -> dict:
    route_count = int(route_count)
    if not 1 <= route_count <= 4:
        raise ValueError("route_count 必须在 1 到 4 之间")
    max_share_factor = float(max_share_factor)
    max_weight_factor = float(max_weight_factor)
    edge_penalty_factor = float(edge_penalty_factor)
    max_attempts = int(max_attempts)
    if not 0 <= max_share_factor <= 1:
        raise ValueError("max_share_factor 必须在 0 到 1 之间")
    if not math.isfinite(max_weight_factor) or max_weight_factor < 1:
        raise ValueError("max_weight_factor 必须是不小于 1 的有限数")
    if not math.isfinite(edge_penalty_factor) or edge_penalty_factor <= 1:
        raise ValueError("edge_penalty_factor 必须是大于 1 的有限数")
    if not 1 <= max_attempts <= 24:
        raise ValueError("max_attempts 必须在 1 到 24 之间")

    require_charging, vehicle_range_km, reserve_range_km = _normalise_charging_options(
        require_charging=require_charging,
        vehicle_range_km=vehicle_range_km,
        reserve_range_km=reserve_range_km,
    )
    if require_charging or vehicle_range_km is not None:
        snapshot_options = {
            **snapshot_options,
            "prefer_charging": True,
            "charging_bias": True,
        }


    snapshot = build_request_snapshot(backend, profile, **snapshot_options)
    base_weights = snapshot["weights"]
    allowed = snapshot["allowed"]
    supported_algorithms = {"Dijkstra", "A*", "双向 A*", "CH"}
    if algorithm not in supported_algorithms:
        raise ValueError(f"不支持的搜索算法：{algorithm}")
    if (
        route_count == 1 and algorithm != "A*" and snapshot["active_traffic_events"] == 0
        and not require_charging and vehicle_range_km is None
        and not snapshot_options.get("traffic_slot")
        and not snapshot_options.get("avoid_traffic")
        and not snapshot_options.get("hard_avoid_traffic")
    ):
        avoid_highway = bool(snapshot_options.get("avoid_highway"))
        avoid_toll = bool(snapshot_options.get("avoid_toll"))
        avoid_traffic = bool(snapshot_options.get("avoid_traffic"))
        use_observed_speed = bool(snapshot_options.get("use_observed_speed"))
        prefer_scenic = bool(snapshot_options.get("prefer_scenic"))
        prefer_charging = bool(snapshot_options.get("prefer_charging"))
        if algorithm == "CH" and (
            profile != "shortest" or avoid_highway or avoid_toll or avoid_traffic
            or use_observed_speed or prefer_scenic or prefer_charging
        ):
            raise ValueError("CH 缓存按路段距离构建；单路线 CH 只支持最短目标且不能叠加偏好")
        result = backend.plan(
            start, target, algorithm, capture_snapshots=capture_snapshots,
            profile=profile, avoid_highway=avoid_highway,
            avoid_toll=avoid_toll, avoid_traffic=avoid_traffic,
            use_observed_speed=use_observed_speed,
            prefer_scenic=prefer_scenic, prefer_charging=prefer_charging,
        )
        if not result.get("path"):
            raise NoRouteError("当前路网和偏好条件下没有找到可行路径")
        candidate = _enrich_candidate(backend, result, snapshot, profile)
        if not _apply_charging_accessibility(
            candidate, require_charging=require_charging,
            vehicle_range_km=vehicle_range_km, reserve_range_km=reserve_range_km,
        ):
            fallback = _plan_charging_waypoint(
                backend, start, target, profile=profile,
                snapshot_options=snapshot_options,
                require_charging=require_charging,
                vehicle_range_km=vehicle_range_km,
                reserve_range_km=reserve_range_km,
            )
            if fallback is None:
                raise NoRouteError(_no_route_message(snapshot_options, charging_failed=True))
            candidate = fallback
        candidate.update({
            "id": "route_1", "route_id": "route_1",
            "label": PROFILE_LABELS.get(profile, profile),
            "algorithm_used": algorithm,
            "overlap_ratio": 0.0, "cost_ratio": 1.0,
            "generation_attempt": 1,
        })
        _attach_route_comparison(backend, candidate, candidate, "route_1")
        return {
            "routes": [candidate],
            "requested_route_count": 1,
            "returned_route_count": 1,
            "attempts": 1,
            "rejections": {"duplicate": 0, "overlap": 0, "weight": 0, "blocked": 0},
            "max_share_factor": max_share_factor,
            "max_weight_factor": max_weight_factor,
            "edge_penalty_factor": edge_penalty_factor,
            "departure_time": snapshot["departure_time"],
            "traffic_data_source": snapshot["traffic_data_source"],
            "active_traffic_events": 0,
            "unknown_traffic_edge_ids": snapshot["unknown_traffic_edge_ids"],
            "traffic_preference": snapshot["traffic_preference"],
        }
    penalties = np.ones(len(base_weights), dtype=np.float64)
    accepted: list[dict] = []
    seen: set[tuple[int, ...]] = set()
    rejection_counts = {
        "duplicate": 0, "overlap": 0, "weight": 0, "blocked": 0,
        "charging": 0,
    }
    charging_failed = False
    attempts = 0
    initial_weights = np.where(allowed, base_weights, BLOCKED_WEIGHT)

    with backend.request_astar_session(initial_weights) as session:
        while attempts < max_attempts and len(accepted) < route_count:
            attempts += 1
            request_weights = np.where(allowed, base_weights * penalties, BLOCKED_WEIGHT)
            result = session.plan(
                start, target, request_weights,
                capture_snapshots=capture_snapshots and not accepted,
            )
            edge_ids = [int(edge_id) for edge_id in result.get("edge_ids", [])]
            if not edge_ids and str(start) != str(target):
                break
            positions = _path_positions(backend, edge_ids)
            if any(not bool(allowed[position]) for position in positions):
                rejection_counts["blocked"] += 1
                break

            key = tuple(edge_ids)
            candidate = _enrich_candidate(backend, result, snapshot, profile)
            overlaps = [_overlap_ratio(backend, edge_ids, item["edge_ids"]) for item in accepted]
            max_overlap = max(overlaps, default=0.0)
            best_cost = accepted[0]["objective_cost"] if accepted else candidate["objective_cost"]
            cost_ratio = candidate["objective_cost"] / best_cost if best_cost > 0 else 1.0
            accepted_candidate = True
            charging_ok = _apply_charging_accessibility(
                candidate, require_charging=require_charging,
                vehicle_range_km=vehicle_range_km, reserve_range_km=reserve_range_km,
            )
            if not charging_ok:
                fallback = _plan_charging_waypoint(
                    backend, start, target, profile=profile,
                    snapshot_options=snapshot_options,
                    require_charging=require_charging,
                    vehicle_range_km=vehicle_range_km,
                    reserve_range_km=reserve_range_km,
                    session=session,
                )
                if fallback is not None:
                    candidate = fallback
                    key = tuple(candidate["edge_ids"])
                    charging_ok = True
            if not charging_ok:
                rejection_counts["charging"] += 1
                charging_failed = True
                accepted_candidate = False
            elif key in seen:
                rejection_counts["duplicate"] += 1
                accepted_candidate = False
            elif accepted and max_overlap > max_share_factor:
                rejection_counts["overlap"] += 1
                accepted_candidate = False
            elif accepted and cost_ratio > max_weight_factor:
                rejection_counts["weight"] += 1
                accepted_candidate = False

            seen.add(key)
            if accepted_candidate:
                index = len(accepted) + 1
                candidate.update({
                    "id": f"route_{index}",
                    "route_id": f"route_{index}",
                    "label": PROFILE_LABELS.get(profile, profile) if index == 1 else f"备选路线 {index - 1}",
                    "overlap_ratio": round(max_overlap, 6),
                    "cost_ratio": round(cost_ratio, 6),
                    "generation_attempt": attempts,
                })
                accepted.append(candidate)

            if positions:
                penalties[positions] *= edge_penalty_factor
                if not accepted_candidate and overlaps:
                    most_similar = accepted[int(np.argmax(overlaps))]
                    shared = set(edge_ids).intersection(most_similar["edge_ids"])
                    shared_positions = [backend.edge_position_by_id[edge_id] for edge_id in shared]
                    if shared_positions:
                        penalties[shared_positions] *= edge_penalty_factor

    if not accepted:
        raise NoRouteError(_no_route_message(snapshot_options, charging_failed=charging_failed))
    for candidate in accepted:
        _attach_route_comparison(backend, candidate, accepted[0], "route_1")
    return {
        "routes": accepted,
        "requested_route_count": route_count,
        "returned_route_count": len(accepted),
        "attempts": attempts,
        "rejections": rejection_counts,
        "max_share_factor": max_share_factor,
        "max_weight_factor": max_weight_factor,
        "edge_penalty_factor": edge_penalty_factor,
        "departure_time": snapshot["departure_time"],
        "traffic_data_source": snapshot["traffic_data_source"],
        "active_traffic_events": snapshot["active_traffic_events"],
        "unknown_traffic_edge_ids": snapshot["unknown_traffic_edge_ids"],
        "traffic_preference": snapshot["traffic_preference"],
    }


def _objective_profile_order(primary_profile: str, route_count: int) -> list[str]:
    if primary_profile not in PROFILE_LABELS:
        raise ValueError(f"不支持的路线目标：{primary_profile}")
    ordered = [primary_profile]
    ordered.extend(profile for profile in CORE_OBJECTIVE_PROFILES if profile != primary_profile)
    return ordered[:route_count]


def _objective_caps(
    fastest: dict,
    shortest: dict,
    *,
    max_time_factor: float,
    max_distance_factor: float,
    signal_time_factor: float,
    signal_distance_factor: float,
    scenic_time_factor: float,
    scenic_distance_factor: float,
) -> dict[str, dict[str, float]]:
    """Return the strict dual budget for each specialised objective."""
    fastest_time = max(float(fastest["estimated_time_s"]), 0.001)
    shortest_distance = max(float(shortest["distance_m"]), 0.001)
    limits = {
        "signals": (
            min(OBJECTIVE_TIME_CAP["signals"], signal_time_factor - 1.0, max_time_factor - 1.0),
            min(OBJECTIVE_DISTANCE_CAP["signals"], signal_distance_factor - 1.0, max_distance_factor - 1.0),
        ),
        "scenic": (
            min(OBJECTIVE_TIME_CAP["scenic"], scenic_time_factor - 1.0, max_time_factor - 1.0),
            min(OBJECTIVE_DISTANCE_CAP["scenic"], scenic_distance_factor - 1.0, max_distance_factor - 1.0),
        ),
    }
    caps: dict[str, dict[str, float]] = {}
    for profile, (tau, delta) in limits.items():
        caps[profile] = {
            "time_s": (1.0 + tau) * fastest_time,
            "distance_m": (1.0 + delta) * shortest_distance,
            "time_ratio": 1.0 + tau,
            "distance_ratio": 1.0 + delta,
        }
    return caps


def _candidate_key(candidate: dict) -> tuple[int, ...]:
    return tuple(int(edge_id) for edge_id in candidate.get("edge_ids", []))


def _target_metric(profile: str, candidate: dict) -> int:
    """Return the metric the profile optimises (fewer signals / more POIs)."""
    if profile == "signals":
        return int(candidate["signal_count"])
    return int(candidate.get("scenic_unique_poi_count", candidate["scenic_count"]))


HARD_PREFERENCE_LABELS = {
    "avoid_highway": "禁止高速",
    "avoid_toll": "禁止收费",
    "hard_avoid_traffic": "完全避开拥堵",
    "closed_edges": "封路",
}


def _charging_coverage_pct(backend) -> float:
    counts = getattr(backend, "charging_counts", None)
    if counts is None or len(counts) == 0:
        return 0.0
    return round(float(np.mean(np.asarray(counts) > 0) * 100.0), 3)


def _preference_report(
    backend, route: dict, baseline_route: dict | None, options: dict,
    unconstrained_route: dict | None = None,
) -> dict:
    """Describe which preferences were requested, satisfied and at what cost.

    Deltas are measured against the same request without soft preferences
    (``baseline_route``), so a preference that does not change the route is
    reported as "no benefit" instead of looking successful just because the
    route happens to pass a scenic edge or charger.
    """
    distance_m = max(float(route["distance_m"]), 1e-6)
    baseline = None
    if baseline_route is not None:
        baseline = {
            "distance_m": baseline_route["distance_m"],
            "estimated_time_s": baseline_route["estimated_time_s"],
        }

    def time_delta_pct() -> float | None:
        if baseline_route is None or float(baseline_route["estimated_time_s"]) <= 0:
            return None
        return round(
            (float(route["estimated_time_s"]) / float(baseline_route["estimated_time_s"]) - 1.0) * 100.0,
            2,
        )

    hard: dict[str, dict] = {}
    if options.get("avoid_highway"):
        violation = float(route["highway_distance_ratio"]) * distance_m
        hard["avoid_highway"] = {
            "requested": True,
            "satisfied": violation <= 1e-6,
            "violation_m": round(violation, 1),
        }
    if options.get("avoid_toll"):
        violation = float(route["toll_distance_ratio"]) * distance_m
        hard["avoid_toll"] = {
            "requested": True,
            "satisfied": violation <= 1e-6,
            "violation_m": round(violation, 1),
        }
    if options.get("hard_avoid_traffic"):
        violation = float(route["congested_distance_ratio"]) * distance_m
        hard["hard_avoid_traffic"] = {
            "requested": True,
            "satisfied": violation <= 1e-6,
            "violation_m": round(violation, 1),
        }
    events = list(options.get("traffic_events") or [])
    closed_ids = {
        int(event["edge_id"]) for event in events
        if isinstance(event, dict) and event.get("closed") and "edge_id" in event
    }
    if closed_ids:
        used = closed_ids.intersection(int(edge_id) for edge_id in route["edge_ids"])
        hard["closed_edges"] = {
            "requested": True,
            "satisfied": not used,
            "violation_count": len(used),
        }

    soft: dict[str, dict] = {}
    baseline_poi = 0
    baseline_charging = 0
    baseline_congested_ratio = 0.0
    if baseline_route is not None:
        baseline_poi = int(baseline_route.get(
            "scenic_unique_poi_count", baseline_route["scenic_count"],
        ))
        baseline_charging = int(baseline_route["charging_count"])
        baseline_congested_ratio = float(baseline_route["congested_distance_ratio"])
    if options.get("prefer_scenic"):
        route_poi = int(route.get("scenic_unique_poi_count", route["scenic_count"]))
        delta = route_poi - baseline_poi
        soft["prefer_scenic"] = {
            "requested": True,
            "accepted": delta > 0,
            "scenic_delta": delta,
            "time_delta_pct": time_delta_pct(),
            "reason": "" if delta > 0 else "no_extra_poi",
        }
    if options.get("prefer_charging"):
        count = int(route["charging_count"])
        coverage = _charging_coverage_pct(backend)
        required = bool(options.get("require_charging"))
        if required:
            accessible = bool(
                route.get("charging_accessibility", {}).get("accessible", count > 0)
            )
            accepted, reason = accessible, "" if accessible else "charging_accessibility"
        else:
            delta = count - baseline_charging
            accepted = delta > 0
            reason = "" if delta > 0 else (
                "low_coverage" if coverage < 1.0 else "no_extra_charger"
            )
        soft["prefer_charging"] = {
            "requested": True,
            "required": required,
            "accepted": accepted,
            "charging_count": count,
            "charging_delta": count - baseline_charging,
            "max_gap_m": route.get("max_charging_gap_m", 0.0),
            "data_coverage_pct": coverage,
            "reason": reason,
        }
    if options.get("avoid_traffic") and not options.get("hard_avoid_traffic"):
        delta_m = (
            float(route["congested_distance_ratio"]) - baseline_congested_ratio
        ) * distance_m
        soft["avoid_traffic"] = {
            "requested": True,
            "accepted": delta_m < -1.0,
            "congested_distance_delta_m": round(delta_m, 1),
            "time_delta_pct": time_delta_pct(),
            "reason": "" if delta_m < -1.0 else "no_congestion_detour",
        }
    hard_cost = None
    if unconstrained_route is not None:
        unc_time = float(unconstrained_route["estimated_time_s"])
        unc_distance = float(unconstrained_route["distance_m"])
        hard_cost = {
            "time_delta_pct": round((float(route["estimated_time_s"]) / unc_time - 1.0) * 100.0, 2) if unc_time > 0 else None,
            "distance_delta_pct": round((float(route["distance_m"]) / unc_distance - 1.0) * 100.0, 2) if unc_distance > 0 else None,
        }
    return {
        "baseline": baseline,
        "hard_cost": hard_cost,
        "changed_vs_baseline": (
            baseline_route is None or route["edge_ids"] != baseline_route["edge_ids"]
        ),
        "hard": hard,
        "soft": soft,
    }


def _diagnose_no_route(backend, start: str, target: str, options: dict) -> str:
    """Identify which hard preference actually blocks the route."""
    requested = [
        key for key in ("avoid_highway", "avoid_toll", "hard_avoid_traffic")
        if options.get(key)
    ]
    events = list(options.get("traffic_events") or [])
    if any(isinstance(event, dict) and event.get("closed") for event in events):
        requested.append("closed_edges")
    if not requested:
        return ""
    culprits: list[str] = []
    for key in requested:
        relaxed = dict(options)
        if key == "closed_edges":
            relaxed["traffic_events"] = [
                event for event in events
                if not (isinstance(event, dict) and event.get("closed"))
            ]
        else:
            relaxed[key] = False
        try:
            snapshot = build_request_snapshot(backend, "fastest", **relaxed)
            weights = np.where(snapshot["allowed"], snapshot["weights"], BLOCKED_WEIGHT)
            with backend.request_astar_session(weights) as session:
                result = session.plan(start, target, weights)
            if result.get("path"):
                culprits.append(key)
        except Exception:
            continue
    if not culprits:
        return ""
    labels = "、".join(HARD_PREFERENCE_LABELS.get(key, key) for key in culprits)
    if len(culprits) == 1:
        return f"无可行路线：主要是「{labels}」导致，放开该约束后可通行"
    return f"无可行路线：硬约束叠加（{labels}），需放宽至少一项"


def plan_objective_routes(
    backend,
    start: str,
    target: str,
    *,
    primary_profile: str = "fastest",
    algorithm: str = "A*",
    route_count: int = 4,
    max_time_factor: float = 1.50,
    max_distance_factor: float = 1.50,
    signal_max_time_factor: float = 1.20,
    signal_max_distance_factor: float = 1.30,
    scenic_max_time_factor: float = 1.30,
    scenic_max_distance_factor: float = 1.30,
    signal_candidate_weights_s: Iterable[float] = SIGNAL_CANDIDATE_WEIGHTS_S,
    scenic_candidate_weights: Iterable[float] = SCENIC_CANDIDATE_WEIGHTS,
    capture_snapshots: bool = False,
    require_charging: bool = False,
    vehicle_range_km: float | None = None,
    reserve_range_km: float = 0.0,
    **snapshot_options,
) -> dict:
    """Return objective routes selected under a strict dual budget.

    Fastest/shortest remain exact baseline searches.  Signal and scenic edge
    weights only generate candidates, and the final choice optimises the
    target metric inside a budget that bounds **both** the extra time (against
    the fastest route) and the extra distance (against the shortest route).
    When nothing inside the budget beats the fastest route on the target
    metric, the fastest route is returned with ``fallback_reason`` set, so a
    specialised route can never be worse than the fastest baseline on the
    metric it advertises.
    """
    route_count = int(route_count)
    if not 1 <= route_count <= 4:
        raise ValueError("route_count 必须在 1 到 4 之间")
    max_time_factor = float(max_time_factor)
    max_distance_factor = float(max_distance_factor)
    if not math.isfinite(max_time_factor) or max_time_factor < 1:
        raise ValueError("max_time_factor 必须是不小于 1 的有限数")
    if not math.isfinite(max_distance_factor) or max_distance_factor < 1:
        raise ValueError("max_distance_factor 必须是不小于 1 的有限数")
    factor_values = {
        "signal_max_time_factor": signal_max_time_factor,
        "signal_max_distance_factor": signal_max_distance_factor,
        "scenic_max_time_factor": scenic_max_time_factor,
        "scenic_max_distance_factor": scenic_max_distance_factor,
    }
    for name, value in factor_values.items():
        value = float(value)
        if not math.isfinite(value) or value < 1:
            raise ValueError(f"{name} 必须是不小于 1 的有限数")
        factor_values[name] = value
    if algorithm not in {"Dijkstra", "A*", "双向 A*", "CH"}:
        raise ValueError(f"不支持的搜索算法：{algorithm}")

    def normalise_candidate_weights(values: Iterable[float], label: str) -> tuple[float, ...]:
        result = tuple(dict.fromkeys(float(value) for value in values))
        if not result or len(result) > 8:
            raise ValueError(f"{label}候选权重数量必须在 1 到 8 之间")
        if any(not math.isfinite(value) or value < 0 for value in result):
            raise ValueError(f"{label}候选权重必须是有限非负数")
        return result

    signal_weights = normalise_candidate_weights(signal_candidate_weights_s, "红绿灯")
    scenic_weights = normalise_candidate_weights(scenic_candidate_weights, "风景")

    require_charging, vehicle_range_km, reserve_range_km = _normalise_charging_options(
        require_charging=require_charging,
        vehicle_range_km=vehicle_range_km,
        reserve_range_km=reserve_range_km,
    )
    if require_charging or vehicle_range_km is not None:
        snapshot_options = {
            **snapshot_options,
            "prefer_charging": True,
            "charging_bias": True,
        }


    # Test-only weight overrides must not leak into the fixed candidate pool.
    snapshot_options = dict(snapshot_options)
    snapshot_options.pop("signal_count_penalty_s", None)
    snapshot_options.pop("scenic_discount_per_poi", None)
    objective_snapshot_options = {**snapshot_options, "prefer_scenic": False}

    soft_requested = any(
        bool(snapshot_options.get(key))
        for key in ("prefer_scenic", "prefer_charging", "avoid_traffic")
    )
    hard_requested = any(
        bool(snapshot_options.get(key))
        for key in ("avoid_highway", "avoid_toll", "hard_avoid_traffic")
    )
    baseline_options = {
        key: value for key, value in snapshot_options.items()
        if key not in ("prefer_scenic", "prefer_charging", "avoid_traffic", "charging_bias")
    }
    baseline_options["charging_bias"] = False
    unconstrained_options = {
        **baseline_options,
        "avoid_highway": False,
        "avoid_toll": False,
        "hard_avoid_traffic": False,
    }
    preference_baseline: dict | None = None
    unconstrained_baseline: dict | None = None

    requested_profiles = _objective_profile_order(primary_profile, route_count)
    prefer_scenic_requested = bool(snapshot_options.get("prefer_scenic"))
    generate_scenic = "scenic" in requested_profiles or prefer_scenic_requested

    def charging_fallback():
        if not require_charging:
            return None
        try:
            fallback = plan_alternative_routes(
                backend, start, target, profile=primary_profile,
                algorithm=algorithm, route_count=1,
                capture_snapshots=capture_snapshots,
                require_charging=require_charging,
                vehicle_range_km=vehicle_range_km,
                reserve_range_km=reserve_range_km,
                **snapshot_options,
            )
        except NoRouteError:
            return None
        return fallback if fallback.get("routes") else None

    first_snapshot = build_request_snapshot(backend, "fastest", **objective_snapshot_options)
    initial = np.where(
        first_snapshot["allowed"], first_snapshot["weights"], BLOCKED_WEIGHT,
    )
    primary_metadata = {
        "departure_time": first_snapshot["departure_time"],
        "traffic_data_source": first_snapshot["traffic_data_source"],
        "traffic_preference": first_snapshot["traffic_preference"],
        "active_traffic_events": first_snapshot["active_traffic_events"],
        "unknown_traffic_edge_ids": first_snapshot["unknown_traffic_edge_ids"],
        "soft_preference_fallback": False,
    }
    pools: dict[str, list[dict]] = {profile: [] for profile in CORE_OBJECTIVE_PROFILES}
    seen_by_profile: dict[str, set[tuple[int, ...]]] = {
        profile: set() for profile in CORE_OBJECTIVE_PROFILES
    }
    objective_attempts: dict[str, list[tuple[float, dict | None]]] = {
        "signals": [], "scenic": [],
    }
    all_candidates: list[dict] = []
    caps: dict[str, dict[str, float]] = {}
    search_attempts = 0
    duplicate_candidates = 0
    captured_primary = False

    with backend.request_astar_session(initial) as session:
        def search_candidate(
            profile: str, snapshot: dict, weight: float | None,
        ) -> dict | None:
            nonlocal search_attempts, duplicate_candidates, captured_primary
            search_attempts += 1
            request_weights = np.where(snapshot["allowed"], snapshot["weights"], BLOCKED_WEIGHT)
            capture = bool(
                capture_snapshots and profile == primary_profile and not captured_primary
            )
            result = session.plan(
                start, target, request_weights,
                capture_snapshots=capture,
            )
            captured_primary |= capture
            if not result.get("path") and str(start) != str(target):
                return None
            positions = _path_positions(backend, result.get("edge_ids", []))
            if any(not bool(snapshot["allowed"][position]) for position in positions):
                return None
            edge_key = tuple(int(edge_id) for edge_id in result.get("edge_ids", []))
            if edge_key in seen_by_profile[profile]:
                duplicate_candidates += 1
                return next(
                    candidate for candidate in pools[profile]
                    if _candidate_key(candidate) == edge_key
                )
            candidate = _enrich_candidate(backend, result, snapshot, profile)
            charging_ok = _apply_charging_accessibility(
                candidate, require_charging=require_charging,
                vehicle_range_km=vehicle_range_km, reserve_range_km=reserve_range_km,
            )
            if not charging_ok:
                return None
            candidate["candidate_generation"] = {
                "profile": profile,
                "weight": weight,
                "search_attempt": search_attempts,
            }
            pools[profile].append(candidate)
            seen_by_profile[profile].add(edge_key)
            all_candidates.append(candidate)
            return candidate

        def snapshot_for(profile: str, weight: float) -> dict:
            if profile == "signals":
                return build_request_snapshot(
                    backend, "signals", signal_count_penalty_s=weight, **objective_snapshot_options,
                )
            return build_request_snapshot(
                backend, "scenic", scenic_discount_per_poi=weight, **objective_snapshot_options,
            )

        def search_weighted(profile: str, weight: float) -> dict | None:
            candidate = search_candidate(profile, snapshot_for(profile, weight), weight)
            objective_attempts[profile].append((float(weight), candidate))
            return candidate

        def bisect_budget(profile: str) -> None:
            """Refine the candidate that sits closest to the time budget edge."""
            steps = BISECTION_STEPS.get(profile, 0)
            if steps <= 0 or profile not in caps:
                return
            time_cap = caps[profile]["time_s"]
            records = [
                (weight, candidate)
                for weight, candidate in objective_attempts[profile]
                if candidate is not None
            ]
            feasible = [
                weight for weight, candidate in records
                if float(candidate["estimated_time_s"]) <= time_cap + 1e-9
            ]
            infeasible = [
                weight for weight, candidate in records
                if float(candidate["estimated_time_s"]) > time_cap + 1e-9
            ]
            if not feasible or not infeasible:
                return
            low, high = max(feasible), min(infeasible)
            for _ in range(steps):
                if high <= low * 1.02:
                    break
                middle = math.sqrt(max(low, 1e-6) * high)
                candidate = search_weighted(profile, middle)
                if candidate is None:
                    break
                if float(candidate["estimated_time_s"]) <= time_cap + 1e-9:
                    low = middle
                else:
                    high = middle

        fastest = search_candidate("fastest", first_snapshot, None)
        shortest = search_candidate(
            "shortest", build_request_snapshot(backend, "shortest", **objective_snapshot_options), None,
        )
        if soft_requested:
            baseline_snapshot = build_request_snapshot(
                backend, "fastest", **baseline_options,
            )
            baseline_weights = np.where(
                baseline_snapshot["allowed"], baseline_snapshot["weights"], BLOCKED_WEIGHT,
            )
            baseline_result = session.plan(start, target, baseline_weights)
            if baseline_result.get("path"):
                preference_baseline = _enrich_candidate(
                    backend, baseline_result, baseline_snapshot, "fastest",
                )
                _apply_charging_accessibility(
                    preference_baseline,
                    require_charging=require_charging,
                    vehicle_range_km=vehicle_range_km,
                    reserve_range_km=reserve_range_km,
                )
        if hard_requested:
            unconstrained_snapshot = build_request_snapshot(
                backend, "fastest", **unconstrained_options,
            )
            unconstrained_weights = np.where(
                unconstrained_snapshot["allowed"],
                unconstrained_snapshot["weights"],
                BLOCKED_WEIGHT,
            )
            unconstrained_result = session.plan(start, target, unconstrained_weights)
            if unconstrained_result.get("path"):
                unconstrained_baseline = _enrich_candidate(
                    backend, unconstrained_result, unconstrained_snapshot, "fastest",
                )
                _apply_charging_accessibility(
                    unconstrained_baseline,
                    require_charging=require_charging,
                    vehicle_range_km=vehicle_range_km,
                    reserve_range_km=reserve_range_km,
                )
        soft_fallback_applied = False
        if (
            soft_requested
            and preference_baseline is not None
            and fastest is not None
            and (
                float(fastest["estimated_time_s"])
                > float(preference_baseline["estimated_time_s"]) * 1.20 + 1e-9
                or float(fastest["distance_m"])
                > float(preference_baseline["distance_m"]) * 1.20 + 1e-9
            )
        ):
            fastest = preference_baseline
            soft_fallback_applied = True
            primary_metadata["soft_preference_fallback"] = True

        if fastest is not None and shortest is not None:
            caps = _objective_caps(
                fastest, shortest,
                max_time_factor=max_time_factor,
                max_distance_factor=max_distance_factor,
                signal_time_factor=factor_values["signal_max_time_factor"],
                signal_distance_factor=factor_values["signal_max_distance_factor"],
                scenic_time_factor=factor_values["scenic_max_time_factor"],
                scenic_distance_factor=factor_values["scenic_max_distance_factor"],
            )
            if "signals" in requested_profiles:
                for weight in signal_weights:
                    search_weighted("signals", weight)
                bisect_budget("signals")
            if generate_scenic:
                for weight in scenic_weights:
                    search_weighted("scenic", weight)
                bisect_budget("scenic")

    if fastest is None or shortest is None:
        fallback = charging_fallback()
        if fallback is not None:
            return fallback
        raise NoRouteError(
            _diagnose_no_route(backend, start, target, snapshot_options)
            or _no_route_message(snapshot_options)
        )
    fastest_reference = fastest
    preferred_scenic: dict | None = None
    if prefer_scenic_requested and preference_baseline is not None:
        baseline_time = max(float(preference_baseline["estimated_time_s"]), 0.001)
        baseline_distance = max(float(preference_baseline["distance_m"]), 0.001)
        baseline_scenic = _target_metric("scenic", preference_baseline)
        scenic_pool = [
            candidate for candidate in [fastest_reference, shortest, *pools["scenic"]]
            if float(candidate["estimated_time_s"]) <= baseline_time * 1.20 + 1e-9
            and float(candidate["distance_m"]) <= baseline_distance * 1.20 + 1e-9
            and _target_metric("scenic", candidate) > baseline_scenic
        ]
        if scenic_pool:
            preferred_scenic = max(
                scenic_pool,
                key=lambda candidate: (
                    _target_metric("scenic", candidate),
                    float(candidate.get("scenic_exposure_ratio", 0.0)),
                    -float(candidate["estimated_time_s"]),
                    -float(candidate["distance_m"]),
                ),
            )
        else:
            soft_fallback_applied = True
            primary_metadata["soft_preference_fallback"] = True
    fastest_time = max(float(fastest_reference["estimated_time_s"]), 0.001)
    shortest_distance = max(float(shortest["distance_m"]), 0.001)

    routes_by_profile: dict[str, dict] = {
        "fastest": preferred_scenic or fastest_reference,
        "shortest": shortest,
    }
    selection_by_profile: dict[str, dict] = {}
    for profile in ("signals", "scenic"):
        if profile not in requested_profiles:
            continue
        cap = caps[profile]
        pool: dict[tuple[int, ...], dict] = {}
        for candidate in [fastest, shortest, *pools[profile]]:
            pool.setdefault(_candidate_key(candidate), candidate)
        feasible = [
            candidate for candidate in pool.values()
            if float(candidate["estimated_time_s"]) <= cap["time_s"] + 1e-9
            and float(candidate["distance_m"]) <= cap["distance_m"] + 1e-9
        ]
        distance_feasible = [
            candidate for candidate in pool.values()
            if float(candidate["distance_m"]) <= cap["distance_m"] + 1e-9
        ]
        time_feasible = [
            candidate for candidate in pool.values()
            if float(candidate["estimated_time_s"]) <= cap["time_s"] + 1e-9
        ]
        baseline_metric = _target_metric(profile, fastest)
        baseline_best = (
            min(
                _target_metric(profile, fastest),
                _target_metric(profile, shortest),
            )
            if profile == "signals"
            else max(
                _target_metric(profile, fastest),
                _target_metric(profile, shortest),
            )
        )
        if profile == "signals":
            chosen = min(
                feasible,
                key=lambda candidate: (
                    _target_metric(profile, candidate),
                    float(candidate["estimated_time_s"]),
                    float(candidate["distance_m"]),
                    _candidate_key(candidate),
                ),
            ) if feasible else None
        else:
            chosen = max(
                feasible,
                key=lambda candidate: (
                    _target_metric(profile, candidate),
                    float(candidate.get("scenic_exposure_ratio", 0.0)),
                    -float(candidate["estimated_time_s"]),
                    -float(candidate["distance_m"]),
                ),
            ) if feasible else None
        gain = 0
        if chosen is not None:
            if profile == "signals":
                gain = baseline_metric - _target_metric(profile, chosen)
            else:
                gain = _target_metric(profile, chosen) - baseline_metric
        fallback_reason = ""
        if gain <= 0:
            fallback_reason = "no_improvement_within_budget"
        elif gain < OBJECTIVE_MIN_GAIN[profile]:
            fallback_reason = "improvement_below_min_gain"
        if fallback_reason:
            chosen = fastest
            gain = 0
        routes_by_profile[profile] = chosen
        selection_by_profile[profile] = {
            "candidate_pool_size": len(pool),
            "feasible_candidate_count": len(feasible),
            "dual_budget_feasible_candidate_count": len(feasible),
            # Kept for backward compatibility with older CSV columns.
            "distance_feasible_candidate_count": len(distance_feasible),
            "time_feasible_candidate_count": len(time_feasible),
            "baseline_reference_metric": baseline_metric,
            "baseline_best_metric": baseline_best,
            "min_gain": OBJECTIVE_MIN_GAIN[profile],
            "gain": gain,
            "selected_metric": _target_metric(profile, chosen),
            "selected_source_profile": chosen.get("objective", ""),
            "selected_generation": (chosen.get("candidate_generation") or {}),
            "distance_limit": cap["distance_ratio"],
            "time_limit": cap["time_ratio"],
            "constraint_satisfied": bool(
                cap is None
                or (
                    float(chosen["estimated_time_s"]) <= cap["time_s"] + 1e-9
                    and float(chosen["distance_m"]) <= cap["distance_m"] + 1e-9
                )
            ),
            "selection_method": "dual_budget_objective_extremum",
            "time_role": "hard_constraint",
            "fallback_reason": fallback_reason,
            "accepted_fallback": bool(fallback_reason),
        }

    accepted: list[dict] = []
    accepted_by_edges: dict[tuple[int, ...], dict] = {}
    rejected_objectives: list[dict] = []
    preference_options = {
        "avoid_highway": bool(snapshot_options.get("avoid_highway")),
        "avoid_toll": bool(snapshot_options.get("avoid_toll")),
        "hard_avoid_traffic": bool(snapshot_options.get("hard_avoid_traffic")),
        "avoid_traffic": bool(snapshot_options.get("avoid_traffic")),
        "prefer_scenic": bool(snapshot_options.get("prefer_scenic")),
        "prefer_charging": bool(snapshot_options.get("prefer_charging")),
        "require_charging": bool(require_charging),
        "traffic_events": list(snapshot_options.get("traffic_events") or []),
    }
    constraint_unsatisfied_objectives: list[str] = []
    for profile in requested_profiles:
        candidate = routes_by_profile.get(profile)
        if candidate is None:
            rejected_objectives.append({
                "profile": profile, "reason": "no_candidate_within_quality_limits",
                **selection_by_profile.get(profile, {}),
            })
            continue
        time_ratio = float(candidate["estimated_time_s"]) / fastest_time
        distance_ratio = float(candidate["distance_m"]) / shortest_distance
        charging_ok = bool(candidate["charging_accessibility"]["accessible"])
        cap = caps.get(profile)
        fallback = bool(selection_by_profile.get(profile, {}).get("fallback_reason"))
        within_time = bool(cap is None or time_ratio <= cap["time_ratio"] + 1e-9)
        within_distance = bool(cap is None or distance_ratio <= cap["distance_ratio"] + 1e-9)
        constraint_satisfied = bool(within_time and within_distance)
        if not constraint_satisfied:
            constraint_unsatisfied_objectives.append(profile)
        quality = {
            "accepted": charging_ok,
            "constraint_satisfied": constraint_satisfied,
            "accepted_fallback": fallback,
            "time_vs_fastest": round(time_ratio, 6),
            "distance_vs_shortest": round(distance_ratio, 6),
            "max_time_factor": round(cap["time_ratio"], 6) if cap else None,
            "max_distance_factor": round(cap["distance_ratio"], 6) if cap else None,
            "budget": {
                "time_ratio": round(time_ratio, 6),
                "distance_ratio": round(distance_ratio, 6),
                "time_cap": round(cap["time_ratio"], 6) if cap else None,
                "distance_cap": round(cap["distance_ratio"], 6) if cap else None,
                "within_time": within_time,
                "within_distance": within_distance,
                "fallback": fallback,
            },
            "fallback_reason": selection_by_profile.get(profile, {}).get("fallback_reason", ""),
        }
        if not charging_ok:
            rejected_objectives.append({"profile": profile, "reason": "charging_accessibility"})
            continue
        edge_key = _candidate_key(candidate)
        duplicate = accepted_by_edges.get(edge_key)
        if duplicate is not None:
            duplicate["profile_ids"].append(profile)
            duplicate.setdefault("also_suits", []).append(PROFILE_LABELS[profile])
            duplicate.setdefault("quality_by_profile", {})[profile] = quality
            if profile in selection_by_profile:
                duplicate.setdefault("selection_by_profile", {})[profile] = selection_by_profile[profile]
            continue
        overlaps = [
            _overlap_ratio(backend, candidate["edge_ids"], item["edge_ids"])
            for item in accepted
        ]
        returned = dict(candidate)
        returned.update({
            "id": profile,
            "route_id": profile,
            "label": PROFILE_LABELS[profile],
            "objective": profile,
            "profile_ids": [profile],
            "algorithm_used": "A*",
            "requested_algorithm": algorithm,
            "overlap_ratio": round(max(overlaps, default=0.0), 6),
            "cost_ratio": 1.0,
            "generation_attempt": search_attempts,
            "quality": quality,
            "quality_by_profile": {profile: quality},
            "selection_by_profile": (
                {profile: selection_by_profile[profile]}
                if profile in selection_by_profile else {}
            ),
            "preference_report": _preference_report(
                backend, candidate, preference_baseline or fastest,
                preference_options,
                unconstrained_baseline if profile == "fastest" else None,
            ),
        })
        accepted.append(returned)
        accepted_by_edges[edge_key] = returned

    if not accepted:
        fallback = charging_fallback()
        if fallback is not None:
            return fallback
        raise NoRouteError(
            _diagnose_no_route(backend, start, target, snapshot_options)
            or _no_route_message(snapshot_options)
        )
    for candidate in accepted:
        _attach_route_comparison(backend, candidate, fastest_reference, "fastest_baseline")

    selected_profiles_by_key: dict[tuple[int, ...], list[str]] = {}
    for profile, candidate in routes_by_profile.items():
        selected_profiles_by_key.setdefault(_candidate_key(candidate), []).append(profile)
    records_by_key: dict[tuple[int, ...], dict] = {}
    for candidate in all_candidates:
        key = _candidate_key(candidate)
        record = records_by_key.get(key)
        if record is None:
            record = {
                "profile": candidate.get("objective", ""),
                "weight": (candidate.get("candidate_generation") or {}).get("weight"),
                "distance_m": candidate["distance_m"],
                "time_s": candidate["estimated_time_s"],
                "signal_count": candidate["signal_count"],
                "scenic_unique_poi_count": candidate.get(
                    "scenic_unique_poi_count", candidate["scenic_count"],
                ),
                "distance_ratio": round(float(candidate["distance_m"]) / shortest_distance, 6),
                "time_ratio": round(float(candidate["estimated_time_s"]) / fastest_time, 6),
                "profiles": [],
            }
            records_by_key[key] = record
        record["profiles"].append(candidate.get("objective", ""))
    for key, record in records_by_key.items():
        record["selected_by"] = sorted(set(selected_profiles_by_key.get(key, [])))
        record["profiles"] = sorted(set(record["profiles"]))
    candidate_records = list(records_by_key.values())

    return {
        "routes": accepted,
        "strategy": "objectives",
        "requested_route_count": route_count,
        "returned_route_count": len(accepted),
        "requested_profiles": requested_profiles,
        "returned_profiles": [profile for route in accepted for profile in route["profile_ids"]],
        "rejected_objectives": rejected_objectives,
        "constraint_unsatisfied_objectives": constraint_unsatisfied_objectives,
        "max_time_factor": max_time_factor,
        "max_distance_factor": max_distance_factor,
        "objective_limits": {
            profile: {
                "distance_factor": cap["distance_ratio"],
                "time_factor": cap["time_ratio"],
            }
            for profile, cap in caps.items()
        },
        "candidate_generation": {
            "strategy": "dual_budget_envelope_pareto_scan",
            "signal_weights_s": list(signal_weights),
            "scenic_weights": list(scenic_weights),
            "bisection_steps": dict(BISECTION_STEPS),
            "search_attempts": search_attempts,
            "duplicate_candidates": duplicate_candidates,
            "unique_signal_candidates": len(pools["signals"]),
            "unique_scenic_candidates": len(pools["scenic"]),
            "candidates": candidate_records,
        },
        **primary_metadata,
    }


def _route_from_edge_ids(backend, edge_ids, snapshot, profile: str) -> dict | None:
    positions = []
    for edge_id in edge_ids:
        position = backend.edge_position_by_id.get(int(edge_id))
        if position is None:
            return None
        positions.append(position)
    if not positions:
        return None
    details = backend._edge_details([int(edge_id) for edge_id in edge_ids])
    path = [backend.node_ids[int(backend.edge_sources[positions[0]])]]
    for position in positions:
        path.append(backend.node_ids[int(backend.indices[position])])
    result = {
        "path": path,
        "edge_ids": [int(edge_id) for edge_id in edge_ids],
        "edges": details,
        "cost": 0.0,
        "expanded": 0,
        "algorithm": "A*",
        "snapshots": [],
    }
    route = _enrich_candidate(backend, result, snapshot, profile)
    route.update({
        "id": "route_1", "route_id": "route_1",
        "label": PROFILE_LABELS.get(profile, profile),
        "objective": profile, "profile_ids": [profile],
        "algorithm_used": "A*", "requested_algorithm": "A*",
        "overlap_ratio": 0.0, "cost_ratio": 1.0,
        "generation_attempt": 1,
    })
    return route


def _edge_endpoints(backend, edge_id: int | None):
    if edge_id is None:
        return None
    position = backend.edge_position_by_id.get(int(edge_id))
    if position is None:
        return None
    return (
        backend.node_ids[int(backend.edge_sources[position])],
        backend.node_ids[int(backend.indices[position])],
    )


def _starts_with_reverse(backend, previous_edge_id: int | None, edge_ids: list[int]) -> bool:
    if previous_edge_id is None or not edge_ids:
        return False
    previous = _edge_endpoints(backend, previous_edge_id)
    first = _edge_endpoints(backend, edge_ids[0])
    return bool(
        previous and first
        and first[0] == previous[1] and first[1] == previous[0]
    )


def plan_reroute(
    backend,
    start: str,
    target: str,
    *,
    trigger: str = "manual",
    previous_edge_ids=(),
    previous_edge_id: int | None = None,
    primary_profile: str = "fastest",
    algorithm: str = "A*",
    route_count: int = 1,
    capture_snapshots: bool = False,
    max_time_factor: float = 1.50,
    max_distance_factor: float = 1.50,
    require_charging: bool = False,
    vehicle_range_km: float | None = None,
    reserve_range_km: float = 0.0,
    **snapshot_options,
) -> dict:
    """Replan from the current position with a trigger-specific policy.

    The new route is compared with the remaining previous route; the previous
    route is kept when it is still valid and the new route is not materially
    faster.  This prevents flicker between near-equal alternatives.
    """
    trigger = str(trigger or "manual")
    options = dict(snapshot_options)
    trigger_applied = True
    policy = "manual"
    if trigger == "traffic":
        options["avoid_traffic"] = True
        policy = "traffic_avoidance"
    elif trigger == "closed":
        has_closed = any(
            isinstance(event, dict) and bool(event.get("closed"))
            for event in options.get("traffic_events") or []
        )
        trigger_applied = has_closed
        policy = "closure_avoidance" if has_closed else "closed_event_missing"
    elif trigger == "battery":
        if vehicle_range_km is None:
            trigger_applied = False
            policy = "battery_range_missing"
        else:
            require_charging = True
            options["prefer_charging"] = True
            options["charging_bias"] = True
            policy = "battery_charging"
    elif trigger == "cost":
        trigger_applied = False
        policy = "cost_model_not_available"
    elif trigger == "off_route":
        policy = "off_route_replan"
    else:
        trigger = "manual"

    snapshot = build_request_snapshot(backend, primary_profile, **options)
    previous_edges = [int(edge_id) for edge_id in previous_edge_ids]
    old_route = _route_from_edge_ids(backend, previous_edges, snapshot, primary_profile)
    old_allowed = bool(previous_edges) and all(
        bool(snapshot["allowed"][backend.edge_position_by_id[int(edge_id)]])
        for edge_id in previous_edges
        if int(edge_id) in backend.edge_position_by_id
    ) and all(int(edge_id) in backend.edge_position_by_id for edge_id in previous_edges)
    old_accessible = False
    if old_route is not None:
        old_accessible = _apply_charging_accessibility(
            old_route, require_charging=require_charging,
            vehicle_range_km=vehicle_range_km, reserve_range_km=reserve_range_km,
        )

    new_result = plan_objective_routes(
        backend, start, target,
        primary_profile=primary_profile,
        algorithm=algorithm,
        route_count=1,
        capture_snapshots=capture_snapshots,
        max_time_factor=max_time_factor,
        max_distance_factor=max_distance_factor,
        require_charging=require_charging,
        vehicle_range_km=vehicle_range_km,
        reserve_range_km=reserve_range_km,
        **options,
    )
    new_route = new_result["routes"][0]

    if old_route is None:
        chosen = new_route
        switch_reason = "no_previous_route"
    elif not old_allowed:
        chosen = new_route
        switch_reason = "old_route_blocked"
    elif require_charging and not old_accessible:
        chosen = new_route
        switch_reason = "old_route_charging_inaccessible"
    elif trigger == "off_route" and new_route["edge_ids"] != old_route["edge_ids"]:
        chosen = new_route
        switch_reason = "off_route_replan"
    elif new_route["edge_ids"] == old_route["edge_ids"]:
        chosen = old_route
        switch_reason = "unchanged"
    else:
        old_time = max(float(old_route["estimated_time_s"]), 0.001)
        improvement = (old_time - float(new_route["estimated_time_s"])) / old_time
        if _starts_with_reverse(backend, previous_edge_id, new_route["edge_ids"]) and improvement < 0.05:
            chosen = old_route
            switch_reason = "uturn_avoided"
        elif improvement < 0.03:
            chosen = old_route
            switch_reason = "no_significant_improvement"
        else:
            chosen = new_route
            switch_reason = "faster_route"

    if chosen is old_route:
        chosen.update({
            "id": "route_1", "route_id": "route_1",
            "label": PROFILE_LABELS.get(primary_profile, primary_profile),
            "objective": primary_profile, "profile_ids": [primary_profile],
            "algorithm_used": "A*", "requested_algorithm": algorithm,
        })

    old_edges = list(old_route["edge_ids"]) if old_route else []
    new_edges = list(chosen["edge_ids"])
    old_set = set(old_edges)
    new_set = set(new_edges)
    changed_distance_m = None
    if old_route is not None:
        changed_distance_m = round(
            sum(
                float(backend.distances_m[backend.edge_position_by_id[int(edge_id)]])
                for edge_id in new_edges if int(edge_id) not in old_set
            )
            + sum(
                float(backend.distances_m[backend.edge_position_by_id[int(edge_id)]])
                for edge_id in old_edges if int(edge_id) not in new_set
            ),
            3,
        )
    extra_time_s = None
    if old_route is not None:
        extra_time_s = round(
            float(chosen["estimated_time_s"]) - float(old_route["estimated_time_s"]), 3,
        )
    rejoin_distance_m = None
    if old_route is not None:
        common_prefix = 0
        while (
            common_prefix < len(old_edges)
            and common_prefix < len(new_edges)
            and old_edges[common_prefix] == new_edges[common_prefix]
        ):
            common_prefix += 1
        if common_prefix == len(old_edges):
            rejoin_distance_m = 0.0
        else:
            travelled = 0.0
            for edge_id in old_edges[common_prefix:]:
                if int(edge_id) in new_set:
                    rejoin_distance_m = round(travelled, 3)
                    break
                travelled += float(backend.distances_m[backend.edge_position_by_id[int(edge_id)]])
    return {
        "routes": [chosen],
        "requested_route_count": 1,
        "returned_route_count": 1,
        "departure_time": snapshot["departure_time"],
        "traffic_data_source": snapshot["traffic_data_source"],
        "traffic_preference": snapshot["traffic_preference"],
        "active_traffic_events": snapshot["active_traffic_events"],
        "unknown_traffic_edge_ids": snapshot["unknown_traffic_edge_ids"],
        "reroute": {
            "trigger": trigger,
            "trigger_applied": trigger_applied,
            "policy": policy,
            "path_changed": bool(previous_edges) and new_edges != previous_edges,
            "changed_distance_m": changed_distance_m,
            "extra_time_s": extra_time_s,
            "rejoin_distance_m": rejoin_distance_m,
            "old_route_blocked": None if old_route is None else (not old_allowed or (require_charging and not old_accessible)),
            "switch_reason": switch_reason,
        },
    }

