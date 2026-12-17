"""高德路线请求的统一封装：v3 和 v5 都走这里，输出格式归一。

为什么要统一：
    后面的匹配、入库脚本都只认一种 steps 结构。
    如果 v3/v5 各写一套，改一处要改三处，而且容易漏。
    把差异全部收在这一层，其余代码完全不用动。

v3 / v5 的实际差异（都是实测出来的）：
    1. 字段位置：v3 平铺 duration/tolls；v5 包在 cost 对象里
    2. tmcs 命名：v3 是 status/distance/polyline；v5 是 tmc_status/tmc_distance/tmc_polyline
    3. 道路名：v3 是 road；v5 是 road_name
    4. 步长：v3 是 distance；v5 是 step_distance
    5. 路线数：v5 在 strategy>=4 时一次返回 3 条；v3 只返回 1 条
    6. **策略码不兼容**：v3 的 7=不走高速；v5 的 7=走高速，只有 1/35/36 才避收费

归一化后的输出（两个版本完全一致）：
    {
      "paths": [
        {
          "distance_m", "duration_s", "tolls", "toll_distance_m",
          "toll_distance_raw", "traffic_lights", "restriction", "strategy_label",
          "steps": [
            {"instruction","road_name","distance_m","duration_s",
             "speed_kmh","tolls","toll_road","traffic_status","polyline"}
          ]
        }, ...
      ],
      "raw": {...原始返回...}
    }
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

V3 = "https://restapi.amap.com/v3/direction/driving"
V5 = "https://restapi.amap.com/v5/direction/driving"

# 策略码在两个版本里含义不同，必须分开定义。
#   v3 实测：1/6/7/8/9 能避开收费；10 与 0 相同（没有效果）
#   v5 实测：1/35/36 能避开收费；7 反而走高速
STRATEGY_V3 = {"fastest": 0, "avoid_toll": 7, "avoid_highway": 7}
# 注意：v3 和 v5 都必须有这个别名。少写一个会让 strategy=7 静默退化成 0，
# 表现为"两个策略返回完全相同的路线"，且不报错。
STRATEGY_V5 = {"fastest": 0, "avoid_toll": 1, "avoid_highway": 1,
               "alternatives": 4}

# v5 想拿到完整字段必须显式声明
V5_FIELDS = "cost,tmcs,polyline,navi,cities"


def _get(url: str, params: dict, timeout: int = 30) -> dict:
    q = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{q}",
                                 headers={"User-Agent": "route-plan-research/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _tmcs_status(tmcs) -> str:
    """从 tmcs 里取一个非'未知'的状态。v3 和 v5 结构不同，这里统一。"""
    for t in (tmcs or []):
        st = t.get("tmc_status") or t.get("status") or ""
        if st and st != "未知":
            return st
    return ""


def _norm_steps(steps, api: str) -> list[dict]:
    out = []
    for s in (steps or []):
        if api == "v5":
            dist = s.get("step_distance")
            cost = s.get("cost") or {}
            dur = cost.get("duration")
            tolls = cost.get("tolls", "")
            toll_road = cost.get("toll_road", "")
            road = s.get("road_name") or ""
        else:
            dist = s.get("distance")
            dur = s.get("duration")
            tolls = s.get("tolls", "")
            toll_road = s.get("toll_road", "")
            road = s.get("road") or ""
        try:
            d = float(dist or 0)
            t = float(dur or 0)
        except (TypeError, ValueError):
            continue
        out.append({
            "instruction": s.get("instruction") or "",
            "road_name": road,
            "distance_m": d,
            "duration_s": t,
            "speed_kmh": round(d / t * 3.6, 2) if t > 0 else None,
            "tolls": tolls,
            "toll_road": toll_road,
            "traffic_status": _tmcs_status(s.get("tmcs")),
            "polyline": s.get("polyline") or "",
        })
    return out


def fetch_route(key: str, origin: str, destination: str,
                strategy_name: str = "fastest", api: str = "v3",
                waypoints: str | None = None) -> dict:
    """请求一条（或多条）路线，返回归一化结果。

    api: "v3" 或 "v5"
    strategy_name: STRATEGY_V3 / STRATEGY_V5 里的键
    waypoints: 仅 v5 支持，格式 "lon,lat;lon,lat"
    """
    if api == "v5":
        st = STRATEGY_V5.get(strategy_name)
        if st is None:
            raise ValueError(f"未知策略名 {strategy_name!r}，v5 可用：{list(STRATEGY_V5)}")
        params = {"key": key, "origin": origin, "destination": destination,
                  "strategy": str(st), "show_fields": V5_FIELDS}
        if waypoints:
            params["waypoints"] = waypoints
        data = _get(V5, params)
    else:
        st = STRATEGY_V3.get(strategy_name)
        if st is None:
            raise ValueError(f"未知策略名 {strategy_name!r}，v3 可用：{list(STRATEGY_V3)}")
        params = {"key": key, "origin": origin, "destination": destination,
                  "strategy": str(st), "extensions": "all"}
        data = _get(V3, params)

    # status/info 提到顶层：调用方（fetch_*.py）统一按 data["status"]=="1" 判断成功，
    # 不这样处理的话 v5 的归一化结果会被全部误判为失败（踩过一次）。
    result = {"status": str(data.get("status")),
              "info": data.get("info"),
              "infocode": data.get("infocode"),
              "count": data.get("count"),
              "paths": [], "raw": data, "api": api,
              "strategy_name": strategy_name, "strategy_code": st}

    if result["status"] != "1":
        return result

    paths = (data.get("route") or {}).get("paths") or []
    for p in paths:
        if api == "v5":
            cost = p.get("cost") or {}
            dur = cost.get("duration")
            tolls = cost.get("tolls", "")
            toll_dist = cost.get("toll_distance", "")
            lights = cost.get("traffic_lights", "")
        else:
            dur = p.get("duration")
            tolls = p.get("tolls", "")
            toll_dist = p.get("toll_distance", "")
            lights = p.get("traffic_lights", "")
        try:
            dist_m = float(p.get("distance") or 0)
            dur_s = float(dur or 0)
        except (TypeError, ValueError):
            dist_m = dur_s = 0.0
        result["paths"].append({
            "distance_m": dist_m,
            "duration_s": dur_s,
            "tolls": tolls,
            "toll_distance_m": _safe_float(toll_dist),
            "traffic_lights": lights,
            "restriction": p.get("restriction", ""),
            "steps": _norm_steps(p.get("steps"), api),
        })
    return result


def _safe_float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None