"""Data-backed route costs shared by navigation requests and route benchmarks."""

from __future__ import annotations

import numpy as np


ROUTE_PROFILES = {
    "fastest": "最快",
    "shortest": "最短",
    "signals": "少红绿灯",
    "efficient": "省能耗",
    "scenic": "风景",
    "charging": "充电站偏好",
}
# “高速” only means OSM motorway/motorway_link.  ``trunk`` is 干线公路/
# 快速路/普通国道: it is often free and ~80 km/h in our data, so treating it
# as an expressway made ``avoid_highway`` fail on 36% of ODs.
HIGHWAY_TYPES = {"motorway", "motorway_link"}
CONGESTED_STATUSES = {"拥堵", "严重拥堵"}

# A transparent reference passenger-car model for the classroom demo.
VEHICLE_MASS_KG = 1800.0
ROLLING_RESISTANCE = 0.010
DRAG_AREA_M2 = 0.65
AIR_DENSITY_KG_M3 = 1.225
DRIVETRAIN_EFFICIENCY = 0.90
GRAVITY_M_S2 = 9.80665
REGEN_EFFICIENCY = 0.50
AUXILIARY_POWER_W = 300.0
BATTERY_CAPACITY_KWH = 60.0
ENERGY_MODEL = "reference_ev_v2"
DEFAULT_VEHICLE = {
    "mass_kg": VEHICLE_MASS_KG,
    "rolling_resistance": ROLLING_RESISTANCE,
    "drag_area_m2": DRAG_AREA_M2,
    "drivetrain_efficiency": DRIVETRAIN_EFFICIENCY,
    "regen_efficiency": REGEN_EFFICIENCY,
    "auxiliary_power_w": AUXILIARY_POWER_W,
    "battery_capacity_kwh": BATTERY_CAPACITY_KWH,
}
VEHICLE_LIMITS = {
    "mass_kg": (500.0, 5000.0),
    "rolling_resistance": (0.005, 0.030),
    "drag_area_m2": (0.20, 2.00),
    "drivetrain_efficiency": (0.50, 1.00),
    "regen_efficiency": (0.00, 0.90),
    "auxiliary_power_w": (0.0, 3000.0),
    "battery_capacity_kwh": (10.0, 200.0),
}


def normalize_vehicle(vehicle: dict | None = None) -> dict:
    """Merge and validate front-end vehicle parameters."""
    if vehicle is None:
        vehicle = {}
    if not isinstance(vehicle, dict):
        raise ValueError("vehicle 必须是 JSON 对象")
    result = {}
    for key, default in DEFAULT_VEHICLE.items():
        raw = vehicle.get(key, default)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"vehicle.{key} 必须是数字") from None
        if not np.isfinite(value):
            raise ValueError(f"vehicle.{key} 必须是有限数")
        low, high = VEHICLE_LIMITS[key]
        if not low <= value <= high:
            raise ValueError(f"vehicle.{key} 必须在 {low} 到 {high} 之间")
        result[key] = value
    return result
SCENIC_DISCOUNT_PER_POI = 1.0
CHARGER_DISCOUNT_PER_POI = 3.0
SIGNAL_COUNT_PENALTY_S = 20.0


def build_elapsed_times(
    *,
    distance_m: np.ndarray,
    base_travel_time_s: np.ndarray,
    observed_speed_kph: np.ndarray,
    observed_speed_points: np.ndarray,
    use_observed_speed: bool = False,
    speed_overrides_kph: np.ndarray | None = None,
    travel_time_factors: np.ndarray | None = None,
) -> np.ndarray:
    """Return physical edge traversal seconds for one immutable request snapshot."""
    distance = np.maximum(np.asarray(distance_m, dtype=np.float64), 0.001)
    elapsed = np.maximum(np.asarray(base_travel_time_s, dtype=np.float64), 0.001).copy()
    observed = (
        (np.asarray(observed_speed_points) > 0)
        & (np.asarray(observed_speed_kph, dtype=np.float64) > 0)
    )
    if use_observed_speed:
        observed_time = distance * 3.6 / np.maximum(observed_speed_kph, 0.1)
        elapsed = np.where(observed, observed_time, elapsed)
    if speed_overrides_kph is not None:
        overrides = np.asarray(speed_overrides_kph, dtype=np.float64)
        has_override = overrides > 0
        override_time = distance * 3.6 / np.maximum(overrides, 0.1)
        elapsed = np.where(has_override, override_time, elapsed)
    if travel_time_factors is not None:
        factors = np.asarray(travel_time_factors, dtype=np.float64)
        if np.any(~np.isfinite(factors)) or np.any(factors <= 0):
            raise ValueError("交通事件的 travel_time_factor 必须是有限正数")
        elapsed *= factors
    return np.ascontiguousarray(np.maximum(elapsed, 0.001), dtype=np.float64)


def build_cost_weights(
    profile: str,
    *,
    distance_m: np.ndarray,
    travel_time_s: np.ndarray,
    signal_wait_s: np.ndarray,
    speed_kph: np.ndarray,
    elevation_gain_m: np.ndarray,
    elevation_loss_m: np.ndarray | None = None,
    elevation_quality_ok: np.ndarray | None = None,
    scenic_count: np.ndarray,
    charging_count: np.ndarray,
    observed_speed_kph: np.ndarray,
    observed_speed_points: np.ndarray,
    use_observed_speed: bool = False,
    prefer_scenic: bool = False,
    prefer_charging: bool = False,
    signal_count: np.ndarray | None = None,
    signal_count_penalty_s: float | None = None,
    scenic_discount_per_poi: float | None = None,
    vehicle: dict | None = None,
) -> np.ndarray:
    """Build nonnegative edge costs in the selected profile's natural unit."""
    if profile not in ROUTE_PROFILES:
        raise ValueError(f"不支持的路线目标：{profile}")
    distance = np.maximum(np.asarray(distance_m, dtype=np.float64), 0.001)
    time_cost = np.maximum(np.asarray(travel_time_s, dtype=np.float64), 0.001)
    observed = (np.asarray(observed_speed_points) > 0) & (np.asarray(observed_speed_kph) > 0)
    if use_observed_speed:
        measured_time = distance * 3.6 / np.maximum(observed_speed_kph, 0.1)
        time_cost = np.where(observed, measured_time, time_cost)

    physical_time = time_cost + np.maximum(signal_wait_s, 0.0)
    signal_penalty = (
        SIGNAL_COUNT_PENALTY_S
        if signal_count_penalty_s is None else float(signal_count_penalty_s)
    )
    scenic_discount = (
        SCENIC_DISCOUNT_PER_POI
        if scenic_discount_per_poi is None else float(scenic_discount_per_poi)
    )
    if not np.isfinite(signal_penalty) or signal_penalty < 0:
        raise ValueError("红绿灯惩罚必须是有限非负数")
    if not np.isfinite(scenic_discount) or scenic_discount < 0:
        raise ValueError("风景奖励系数必须是有限非负数")
    vehicle_params = normalize_vehicle(vehicle)
    if profile == "shortest":
        weights = distance.copy()
    elif profile == "signals":
        counts = np.zeros_like(time_cost) if signal_count is None else np.maximum(signal_count, 0.0)
        weights = time_cost + 2.0 * np.maximum(signal_wait_s, 0.0) + signal_penalty * counts
    elif profile == "efficient":
        speed_m_s = np.maximum(speed_kph, 5.0) / 3.6
        terrain_ok = np.ones_like(distance, dtype=np.bool_) if elevation_quality_ok is None else np.asarray(elevation_quality_ok, dtype=np.bool_)
        climb_m = np.where(terrain_ok, np.maximum(elevation_gain_m, 0.0), 0.0)
        descent_m = np.zeros_like(distance) if elevation_loss_m is None else np.where(terrain_ok, np.maximum(elevation_loss_m, 0.0), 0.0)
        mass = vehicle_params["mass_kg"]
        rolling = vehicle_params["rolling_resistance"]
        drag_area = vehicle_params["drag_area_m2"]
        efficiency = vehicle_params["drivetrain_efficiency"]
        regen_efficiency = vehicle_params["regen_efficiency"]
        auxiliary_power = vehicle_params["auxiliary_power_w"]
        rolling_j = mass * GRAVITY_M_S2 * rolling * distance
        climb_j = mass * GRAVITY_M_S2 * climb_m
        drag_j = 0.5 * AIR_DENSITY_KG_M3 * drag_area * np.square(speed_m_s) * distance
        traction_j = (rolling_j + climb_j + drag_j) / efficiency
        auxiliary_j = auxiliary_power * physical_time
        recovered_j = np.minimum(
            regen_efficiency * mass * GRAVITY_M_S2 * descent_m,
            0.5 * traction_j,
        )
        weights = np.maximum(traction_j + auxiliary_j - recovered_j, 0.0) / 3_600_000.0
    elif profile == "scenic":
        score = np.minimum(np.maximum(scenic_count, 0), 3)
        weights = physical_time / (1.0 + scenic_discount * score)
    elif profile == "charging":
        score = np.minimum(np.maximum(charging_count, 0), 1)
        weights = physical_time / (1.0 + CHARGER_DISCOUNT_PER_POI * score)
    else:
        weights = physical_time.copy()

    if prefer_scenic and profile not in {"scenic", "efficient"}:
        score = np.minimum(np.maximum(scenic_count, 0), 3)
        weights = weights / (1.0 + scenic_discount * score)
    if prefer_charging and profile not in {"charging", "efficient"}:
        score = np.minimum(np.maximum(charging_count, 0), 1)
        weights = weights / (1.0 + CHARGER_DISCOUNT_PER_POI * score)
    return np.ascontiguousarray(np.maximum(weights, 0.000001), dtype=np.float64)


def build_edge_mask(
    highway_forbidden: np.ndarray,
    observed_congested: np.ndarray,
    *,
    avoid_highway: bool = False,
    avoid_traffic: bool = False,
    toll_forbidden: np.ndarray | None = None,
    avoid_toll: bool = False,
    request_closed: np.ndarray | None = None,
) -> np.ndarray:
    mask = np.ones(len(highway_forbidden), dtype=np.bool_)
    if avoid_highway:
        mask &= ~highway_forbidden
    if avoid_traffic:
        mask &= ~observed_congested
    if avoid_toll and toll_forbidden is not None:
        mask &= ~np.asarray(toll_forbidden, dtype=np.bool_)
    if request_closed is not None:
        mask &= ~np.asarray(request_closed, dtype=np.bool_)
    return mask
