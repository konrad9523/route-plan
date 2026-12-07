"""Small, isolated route-options demo used to debug future API integration.

The production route API and visible desktop UI do not import this module yet.
"""
from __future__ import annotations

import heapq
import json
import math
from collections.abc import Mapping, Sequence

ROAD_SPEED_KMH = {
    "motorway": 100.0, "motorway_link": 60.0,
    "trunk": 80.0, "trunk_link": 50.0,
    "primary": 60.0, "primary_link": 40.0,
    "secondary": 50.0, "secondary_link": 35.0,
    "tertiary": 40.0, "tertiary_link": 30.0,
    "unclassified": 30.0, "residential": 30.0,
    "living_street": 15.0, "service": 20.0,
}
DEMO_SIGNAL_DELAY_S = 25.0
DEMO_SCENIC_REWARD_S = 90.0
DEMO_CHARGER_REWARD_S = 60.0
HIGHWAY_TYPES = {"motorway", "motorway_link"}
GOAL_ALIASES = {
    "fastest": "fastest", "最快": "fastest",
    "shortest": "shortest", "最短": "shortest",
    "few_signals": "few_signals", "少红绿灯": "few_signals",
    "scenic": "scenic", "风景": "scenic",
    "charging": "charging", "充电": "charging", "充电桩": "charging",
}
GOAL_LABELS = {
    "fastest": "最快",
    "shortest": "最短",
    "few_signals": "少红绿灯",
    "scenic": "风景",
    "charging": "充电桩",
}


def edge_key(source: str, target: str) -> str:
    return f"{source}>{target}"


def _speed_kmh(edge: Mapping) -> float:
    value = float(edge.get("speed_kmh") or ROAD_SPEED_KMH.get(edge.get("highway", ""), 30.0))
    return max(1.0, value)


def _edge_values(source: str, edge: Mapping, traffic_delays_s: Mapping[str, float]) -> tuple[float, float, float]:
    distance_m = max(0.0, float(edge.get("distance", edge.get("length_m", 0.0))))
    travel_s = distance_m / (_speed_kmh(edge) / 3.6)
    delay_s = max(0.0, float(traffic_delays_s.get(edge_key(source, str(edge["to"])), 0.0)))
    return distance_m, travel_s, delay_s


def _profile_cost(
    goal: str,
    source: str,
    edge: Mapping,
    *,
    avoid_highway: bool,
    avoid_traffic: bool,
    traffic_delays_s: Mapping[str, float],
    signal_nodes: set[str],
    scenic_nodes: set[str],
    charging_nodes: set[str],
    prefer_scenic: bool,
    prefer_charging: bool,
) -> tuple[float, float, float] | None:
    road_type = str(edge.get("highway", ""))
    if avoid_highway and road_type in HIGHWAY_TYPES:
        return None
    distance_m, travel_s, delay_s = _edge_values(source, edge, traffic_delays_s)
    if avoid_traffic and delay_s > 0:
        return None  # Demo toggle treats marked congested edges as closed.

    target = str(edge["to"])
    effective_time_s = travel_s + delay_s
    if goal == "shortest":
        objective_cost = distance_m
    elif goal == "few_signals":
        objective_cost = effective_time_s + (DEMO_SIGNAL_DELAY_S if target in signal_nodes else 0.0)
    elif goal == "scenic":
        reward = DEMO_SCENIC_REWARD_S if target in scenic_nodes else 0.0
        objective_cost = max(0.1, effective_time_s - reward)
    elif goal == "charging":
        reward = DEMO_CHARGER_REWARD_S if target in charging_nodes else 0.0
        objective_cost = max(0.1, effective_time_s - reward)
    else:
        objective_cost = effective_time_s
    if goal != "shortest":
        if prefer_scenic and goal != "scenic" and target in scenic_nodes:
            objective_cost = max(0.1, objective_cost - DEMO_SCENIC_REWARD_S)
        if prefer_charging and goal != "charging" and target in charging_nodes:
            objective_cost = max(0.1, objective_cost - DEMO_CHARGER_REWARD_S)
    return objective_cost, distance_m, effective_time_s


def _search(
    graph: Mapping,
    start: str,
    target: str,
    goal: str,
    *,
    avoid_highway: bool,
    avoid_traffic: bool,
    traffic_delays_s: Mapping[str, float],
    signal_nodes: set[str],
    scenic_nodes: set[str],
    charging_nodes: set[str],
    prefer_scenic: bool,
    prefer_charging: bool,
) -> dict | None:
    coordinates = graph["coordinates"]
    adjacency = graph["adjacency"]
    if start not in coordinates or target not in coordinates:
        raise ValueError("起点和终点必须是当前路网中的节点")

    queue: list[tuple[float, int, str]] = [(0.0, 0, start)]
    best = {start: 0.0}
    parent: dict[str, tuple[str, Mapping]] = {}
    totals = {start: (0.0, 0.0)}  # physical distance, estimated travel time
    expanded = 0
    sequence = 1
    while queue:
        cost, _, current = heapq.heappop(queue)
        if cost != best.get(current):
            continue
        expanded += 1
        if current == target:
            break
        for edge in adjacency.get(current, ()):
            values = _profile_cost(
                goal, current, edge,
                avoid_highway=avoid_highway,
                avoid_traffic=avoid_traffic,
                traffic_delays_s=traffic_delays_s,
                signal_nodes=signal_nodes,
                scenic_nodes=scenic_nodes,
                charging_nodes=charging_nodes,
                prefer_scenic=prefer_scenic,
                prefer_charging=prefer_charging,
            )
            if values is None:
                continue
            edge_cost, distance_m, time_s = values
            next_node = str(edge["to"])
            next_cost = cost + edge_cost
            if next_cost >= best.get(next_node, math.inf):
                continue
            best[next_node] = next_cost
            parent[next_node] = (current, edge)
            old_distance, old_time = totals[current]
            totals[next_node] = (old_distance + distance_m, old_time + time_s)
            heapq.heappush(queue, (next_cost, sequence, next_node))
            sequence += 1

    if target != start and target not in parent:
        return None
    path = [target]
    route_edges = []
    cursor = target
    while cursor != start:
        previous, edge = parent[cursor]
        distance_m, _, _ = _edge_values(previous, edge, traffic_delays_s)
        route_edges.append({
            "from": previous,
            "to": str(edge["to"]),
            "distance_m": distance_m,
            "highway": edge.get("highway", ""),
            "name": edge.get("name", "OSM 道路"),
        })
        path.append(previous)
        cursor = previous
    path.reverse()
    route_edges.reverse()
    distance_m, duration_s = totals[target]
    return {
        "goal": goal,
        "path": path,
        "edges": route_edges,
        "distance_m": round(distance_m, 2),
        "estimated_time_s": round(duration_s, 2),
        "objective_cost": round(best[target], 3),
        "objective_unit": "m" if goal == "shortest" else "s",
        "expanded_nodes": expanded,
        "algorithm": "demo-dijkstra",
    }


def plan_demo_routes(
    graph: Mapping,
    start: str,
    target: str,
    *,
    primary_goal: str = "fastest",
    multi_path: bool = True,
    avoid_highway: bool = False,
    avoid_traffic: bool = False,
    prefer_scenic: bool = False,
    prefer_charging: bool = False,
    traffic_delays_s: Mapping[str, float] | None = None,
    signal_nodes: Sequence[str] = (),
    scenic_nodes: Sequence[str] = (),
    charging_nodes: Sequence[str] = (),
) -> dict:
    """Return demo candidates and the requested primary route.

    Traffic delays and node tags are explicit demo inputs; this module does not
    read or claim to contain live traffic, signal, scenic, or charger data.
    """
    goal = GOAL_ALIASES.get(primary_goal)
    if goal is None:
        raise ValueError(f"不支持的 demo 路线目标：{primary_goal}")
    delays = traffic_delays_s or {}
    signals = {str(node) for node in signal_nodes}
    scenic = {str(node) for node in scenic_nodes}
    chargers = {str(node) for node in charging_nodes}
    requested = [goal]
    if multi_path:
        requested.extend(item for item in ("fastest", "shortest", "few_signals") if item not in requested)
        if prefer_scenic or goal == "scenic":
            requested.append("scenic")
        if prefer_charging or goal == "charging":
            requested.append("charging")
    by_goal = {}
    unique: dict[tuple[str, ...], dict] = {}
    for item in requested:
        candidate = _search(
            graph, str(start), str(target), item,
            avoid_highway=avoid_highway,
            avoid_traffic=avoid_traffic,
            traffic_delays_s=delays,
            signal_nodes=signals,
            scenic_nodes=scenic,
            charging_nodes=chargers,
            prefer_scenic=prefer_scenic,
            prefer_charging=prefer_charging,
        )
        if candidate is None:
            continue
        by_goal[item] = candidate
        key = tuple(candidate["path"])
        if key in unique:
            unique[key]["also_suits"].append(GOAL_LABELS[item])
        else:
            candidate["also_suits"] = [GOAL_LABELS[item]]
            unique[key] = candidate
    primary = by_goal.get(goal)
    return {
        "status": "ok" if primary else "no_route",
        "demo_only": True,
        "cost_note": "演示用速度与偏好奖励为合成值；避开拥堵会封闭请求标记的拥堵边，动态延误由请求显式提供。",
        "primary": primary,
        "routes": list(unique.values()),
    }


def reroute_demo(
    graph: Mapping,
    current_node: str,
    destination: str,
    previous_path: Sequence[str],
    *,
    traffic_delays_s: Mapping[str, float] | None = None,
    **preferences,
) -> dict:
    """Recompute from the vehicle's current node after a traffic update."""
    result = plan_demo_routes(
        graph,
        current_node,
        destination,
        primary_goal="fastest",
        multi_path=False,
        traffic_delays_s=traffic_delays_s,
        **preferences,
    )
    route = result["primary"]
    old_path = [str(node) for node in previous_path]
    new_path = route["path"] if route else []
    try:
        current_index = old_path.index(str(current_node))
        previous_remaining = old_path[current_index:]
    except ValueError:
        previous_remaining = old_path
    result["rerouted"] = bool(route and new_path != previous_remaining)
    result["previous_path"] = old_path
    result["previous_remaining_path"] = previous_remaining
    result["current_node"] = str(current_node)
    return result


def _self_check() -> None:
    graph = {
        "coordinates": {str(node): (0.0, 0.0) for node in range(1, 5)},
        "adjacency": {
            "1": [
                {"to": "2", "distance": 1000, "highway": "residential", "name": "Local"},
                {"to": "3", "distance": 1800, "highway": "primary", "name": "Fast road"},
            ],
            "2": [{"to": "4", "distance": 1000, "highway": "residential", "name": "Local"}],
            "3": [{"to": "4", "distance": 1800, "highway": "primary", "name": "Fast road"}],
            "4": [],
        },
    }
    result = plan_demo_routes(
        graph, "1", "4",
        signal_nodes=("3",), scenic_nodes=("2",), charging_nodes=("3",),
    )
    assert result["primary"]["path"] == ["1", "3", "4"]
    assert next(route for route in result["routes"] if route["goal"] == "shortest")["path"] == ["1", "2", "4"]
    assert any(GOAL_LABELS["few_signals"] in route["also_suits"] and route["path"] == ["1", "2", "4"] for route in result["routes"])
    preferred = plan_demo_routes(
        graph, "1", "4", multi_path=False, prefer_scenic=True,
        scenic_nodes=("2",),
    )
    assert preferred["primary"]["path"] == ["1", "2", "4"]
    rerouted = reroute_demo(
        graph, "1", "4", result["primary"]["path"],
        traffic_delays_s={"1>3": 500}, signal_nodes=("3",),
        scenic_nodes=("2",), charging_nodes=("3",),
    )
    assert rerouted["rerouted"] and rerouted["primary"]["path"] == ["1", "2", "4"]
    print(json.dumps({"status": "ok", "routes": result["routes"], "reroute": rerouted}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _self_check()
