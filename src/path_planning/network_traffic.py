"""Network-wide synthetic congestion field for traffic simulation.

The field is edge-level, deterministic by (dataset, seed, time_step, level), and
is shared by every route in a request.  It is not a microsimulation: it samples
TTI-like travel-time factors from a light/moderate/severe distribution and adds
a small incident cluster on top.
"""

from __future__ import annotations

import numpy as np


DATASET_EVENT_COUNTS = {
    "nanshan": 220,
    "shenzhen": 520,
    "guangdong": 1200,
}

LEVELS = ("off", "light", "moderate", "severe")
LEVEL_MULTIPLIER = {"light": 0.50, "moderate": 1.0, "severe": 1.50}
LEVEL_INCIDENTS = {"light": 1, "moderate": 2, "severe": 3}


def sample_factor(rng: np.random.Generator, level: str = "moderate") -> float:
    """Sample a TTI-like factor from the level's distribution."""
    draw = float(rng.random())
    if level == "light":
        if draw < 0.70:
            return round(float(rng.uniform(1.10, 1.40)), 3)
        if draw < 0.95:
            return round(float(rng.uniform(1.40, 1.80)), 3)
        return round(float(rng.uniform(1.80, 2.20)), 3)
    if level == "severe":
        if draw < 0.25:
            return round(float(rng.uniform(1.20, 1.50)), 3)
        if draw < 0.60:
            return round(float(rng.uniform(1.50, 2.20)), 3)
        if draw < 0.85:
            return round(float(rng.uniform(2.20, 3.20)), 3)
        return round(float(rng.uniform(3.20, 4.50)), 3)
    if draw < 0.50:
        return round(float(rng.uniform(1.20, 1.50)), 3)
    if draw < 0.80:
        return round(float(rng.uniform(1.50, 2.00)), 3)
    if draw < 0.95:
        return round(float(rng.uniform(2.00, 3.00)), 3)
    return round(float(rng.uniform(3.00, 4.00)), 3)


def build_network_scenario(
    backend,
    *,
    seed: int = 20261201,
    time_step: int = 0,
    level: str = "moderate",
    event_count: int | None = None,
    incident_count: int | None = None,
) -> dict:
    """Return a deterministic list of edge travel-time factors."""
    level = str(level or "moderate").lower()
    if level not in LEVELS or level == "off":
        raise ValueError("traffic_level 必须是 light/moderate/severe")
    total_edges = len(backend.edge_ids)
    base_count = DATASET_EVENT_COUNTS.get(
        getattr(backend, "dataset", ""), max(80, total_edges // 2000),
    )
    target = int(event_count or base_count * LEVEL_MULTIPLIER[level])
    target = min(max(target, 20), total_edges)
    incidents = LEVEL_INCIDENTS[level] if incident_count is None else max(0, int(incident_count))
    rng = np.random.default_rng(int(seed) + 1009 * int(time_step))
    positions = rng.choice(total_edges, size=target, replace=False)
    factors: dict[int, float] = {}
    for position in positions:
        edge_id = int(backend.edge_ids[int(position)])
        factors[edge_id] = sample_factor(rng, level)

    # Incidents: one anchor + up to two adjacent edges, forming a small queue.
    for _ in range(incidents):
        anchor_position = int(rng.integers(0, total_edges))
        anchor_id = int(backend.edge_ids[anchor_position])
        factors[anchor_id] = round(float(rng.uniform(2.50, 3.50)), 3)
        source = int(backend.edge_sources[anchor_position])
        start = int(backend.indptr[source])
        end = int(backend.indptr[source + 1])
        for offset, neighbor_position in enumerate(range(start, min(end, start + 2))):
            edge_id = int(backend.edge_ids[neighbor_position])
            factors.setdefault(edge_id, round(float(rng.uniform(1.40, 1.80)), 3))
            if offset >= 1:
                break

    events = [
        {"edge_id": edge_id, "travel_time_factor": factor}
        for edge_id, factor in sorted(factors.items())
    ]
    values = list(factors.values())
    return {
        "seed": int(seed),
        "time_step": int(time_step),
        "level": level,
        "events": events,
        "event_count": len(events),
        "factor_p50": round(float(np.median(values)), 3) if values else 1.0,
        "factor_p90": round(float(np.quantile(values, 0.9)), 3) if values else 1.0,
        "factor_max": round(float(max(values)), 3) if values else 1.0,
    }


def merge_traffic_events(*groups) -> list[dict]:
    """Merge generated and request events by edge ID; max factor, OR closed."""
    merged: dict[int, dict] = {}
    for group in groups:
        for raw in group or []:
            if not isinstance(raw, dict) or "edge_id" not in raw:
                continue
            edge_id = int(raw["edge_id"])
            factor = float(raw.get("travel_time_factor", 1.0) or 1.0)
            closed = bool(raw.get("closed"))
            previous = merged.get(edge_id)
            if previous is None:
                merged[edge_id] = {
                    "edge_id": edge_id,
                    "travel_time_factor": max(1.0, factor),
                    "closed": closed,
                }
            else:
                previous["travel_time_factor"] = max(previous["travel_time_factor"], factor)
                previous["closed"] = previous["closed"] or closed
    return [merged[key] for key in sorted(merged)]


def scenario_summary(scenario: dict | None) -> dict | None:
    if not scenario:
        return None
    return {
        "level": scenario.get("level", "moderate"),
        "seed": scenario.get("seed"),
        "time_step": scenario.get("time_step"),
        "event_count": scenario.get("event_count"),
        "factor_p50": scenario.get("factor_p50"),
        "factor_p90": scenario.get("factor_p90"),
        "factor_max": scenario.get("factor_max"),
    }
