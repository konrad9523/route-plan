"""把充电站 POI 关联到路网边（使用 SQLite 的真实折线几何）。

为什么需要：
    edges 表的 v3_car_charging_count_candidate 来自 OSM，
    广东只有 888 个 POI、深圳只有 48 个，远低于实际。
    用高德 POI 补进来之后，必须把它们落到边上，路径规划才能用。

v2 修正：
    初版用"端点连线"当边，弯道上偏差大，匹配率只有 80.4%。
    本版改用 geometry_wkt 真实折线，按"点到折线"算距离。

做法：
    POI → 半径 R 内的所有边都建 link（不是只取最近一条）。
    因为一条路两侧都可能被算作"经过这个充电站"，
    只取最近边会漏掉平行的反向边。

输入：POI CSV（需含 lon_wgs84 / lat_wgs84）+ 路网 SQLite
输出：
    out/<prefix>_charging_edge_links.csv
    out/<prefix>_charging_edge_counts.csv
    out/<prefix>_charging_match_report.json
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import sys
from array import array
from collections import defaultdict
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

M_PER_DEG_LAT = 110_540.0
M_PER_DEG_LON = 111_320.0 * math.cos(math.radians(22.55))
CELL_M = 300.0
PAD_M = 120.0
HERE = Path(__file__).resolve().parent
OUT = HERE / "out"


def parse_wkt(text: str):
    if not text:
        return []
    i, j = text.find("("), text.rfind(")")
    if i < 0 or j < 0:
        return []
    out = []
    for pair in text[i + 1:j].split(","):
        parts = pair.split()
        if len(parts) >= 2:
            try:
                out.append((float(parts[0]), float(parts[1])))
            except ValueError:
                pass
    return out


def load_edges_sqlite(path: Path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        print("  读节点...")
        nodes = {int(n): (float(lo), float(la)) for n, lo, la in
                 con.execute("SELECT node_id, lon, lat FROM nodes")}
        print(f"    {len(nodes):,}")
        print("  读边与折线...")
        edges = []
        coords = array("d")
        offsets = array("i")
        offsets.append(0)
        for eo, a, b, hw, wkt in con.execute(
                "SELECT edge_order, from_node, to_node, highway, geometry_wkt FROM edges"):
            pa, pb = nodes.get(int(a)), nodes.get(int(b))
            if not pa or not pb:
                offsets.append(len(coords) // 2)
                continue
            pts = parse_wkt(wkt or "") or [pa, pb]
            for lon, lat in pts:
                coords.append(lon * M_PER_DEG_LON)
                coords.append(lat * M_PER_DEG_LAT)
            offsets.append(len(coords) // 2)
            edges.append((int(eo), pa[0], pa[1], pb[0], pb[1], hw or ""))
        print(f"    边 {len(edges):,}，折线点 {len(coords)//2:,}")
        return edges, coords, offsets
    finally:
        con.close()


def load_edges_graphml(path: Path):
    """从 graphml 读边（当 sqlite 不可用时用这个）。

    edge_order 取 XML 文档顺序（0 起），与 graphml_edge_order 一致。
    geometry 是 WKT，缺失时退化成端点连线。
    """
    import xml.etree.ElementTree as ET
    NS = "{http://graphml.graphdrawing.org/xmlns}"
    kname: dict[str, str] = {}
    nodes: dict[str, tuple[float, float]] = {}
    edges = []
    coords = array("d")
    offsets = array("i")
    offsets.append(0)
    n_geom = 0
    print("  解析 graphml（大文件较慢）...")
    doc_order = 0
    for ev, el in ET.iterparse(str(path), events=("start", "end")):
        if ev == "start":
            if el.tag == NS + "key":
                kname[el.get("id")] = el.get("attr.name") or ""
            continue
        if el.tag == NS + "node":
            vals = {}
            for d in el.findall(NS + "data"):
                n = kname.get(d.get("key", ""))
                if n:
                    vals[n] = d.text or ""
            try:
                nodes[el.get("id")] = (float(vals["x"]), float(vals["y"]))
            except (KeyError, ValueError):
                pass
            el.clear()
        elif el.tag == NS + "edge":
            vals = {}
            for d in el.findall(NS + "data"):
                n = kname.get(d.get("key", ""))
                if n:
                    vals[n] = d.text or ""
            pa = nodes.get(el.get("source"))
            pb = nodes.get(el.get("target"))
            if pa and pb:
                pts = parse_wkt(vals.get("geometry") or "")
                if pts:
                    n_geom += 1
                else:
                    pts = [pa, pb]
                for lon, lat in pts:
                    coords.append(lon * M_PER_DEG_LON)
                    coords.append(lat * M_PER_DEG_LAT)
                offsets.append(len(coords) // 2)
                hw = (vals.get("highway") or "unknown").split(",")[0].strip()
                edges.append((doc_order, pa[0], pa[1], pb[0], pb[1], hw))
                doc_order += 1
            else:
                offsets.append(len(coords) // 2)
            el.clear()
    print(f"    边 {len(edges):,}，带折线 {n_geom:,}，折线点 {len(coords)//2:,}")
    return edges, coords, offsets


def build_grid(edges):
    grid = defaultdict(list)
    for i, (eo, x1, y1, x2, y2, hw) in enumerate(edges):
        mx1, my1 = x1 * M_PER_DEG_LON, y1 * M_PER_DEG_LAT
        mx2, my2 = x2 * M_PER_DEG_LON, y2 * M_PER_DEG_LAT
        for cx in range(int((min(mx1, mx2) - PAD_M) // CELL_M),
                        int((max(mx1, mx2) + PAD_M) // CELL_M) + 1):
            for cy in range(int((min(my1, my2) - PAD_M) // CELL_M),
                            int((max(my1, my2) + PAD_M) // CELL_M) + 1):
                grid[(cx, cy)].append(i)
    return grid


def polyline_dist(px, py, coords, start, end):
    if end - start == 1:
        return math.hypot(px - coords[2 * start], py - coords[2 * start + 1])
    if end - start <= 0:
        return float("inf")
    best = float("inf")
    for k in range(start, end - 1):
        x1, y1 = coords[2 * k], coords[2 * k + 1]
        x2, y2 = coords[2 * k + 2], coords[2 * k + 3]
        dx, dy = x2 - x1, y2 - y1
        if dx == 0.0 and dy == 0.0:
            d = math.hypot(px - x1, py - y1)
        else:
            t = ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
        if d < best:
            best = d
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pois", required=True)
    ap.add_argument("--sqlite", required=True)
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--radius", type=float, default=60.0)
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)

    print(f"读路网 {Path(args.sqlite).name}")
    src = Path(args.sqlite)
    if src.suffix.lower() == ".graphml":
        edges, coords, offsets = load_edges_graphml(src)
    else:
        edges, coords, offsets = load_edges_sqlite(src)
    if not edges:
        print("❌ 没有可用边")
        return 1
    grid = build_grid(edges)
    print(f"  网格 {len(grid):,} 格")

    print(f"读 POI {Path(args.pois).name}")
    with open(args.pois, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    print(f"  {len(rows):,} 个 POI")

    links = []
    per_edge = defaultdict(lambda: [0, float("inf")])
    matched = 0
    rings = 1 + int(math.ceil(args.radius / CELL_M))

    for poi in rows:
        try:
            lon = float(poi["lon_wgs84"])
            lat = float(poi["lat_wgs84"])
        except (KeyError, ValueError):
            continue
        px, py = lon * M_PER_DEG_LON, lat * M_PER_DEG_LAT
        cx, cy = int(px // CELL_M), int(py // CELL_M)
        seen = set()
        hit = 0
        for dx in range(-rings, rings + 1):
            for dy in range(-rings, rings + 1):
                for i in grid.get((cx + dx, cy + dy), ()):
                    if i in seen:
                        continue
                    seen.add(i)
                    d = polyline_dist(px, py, coords, offsets[i], offsets[i + 1])
                    if d <= args.radius:
                        eo, x1, y1, x2, y2, hw = edges[i]
                        links.append((poi.get("amap_id", ""), poi.get("name", ""),
                                      eo, round(d, 2), hw))
                        per_edge[eo][0] += 1
                        if d < per_edge[eo][1]:
                            per_edge[eo][1] = d
                        hit += 1
        if hit:
            matched += 1

    print()
    print(f"匹配到边的 POI: {matched:,} / {len(rows):,}"
          f"  ({matched/max(len(rows),1)*100:.1f}%)")
    print(f"link 总数      : {len(links):,}")
    print(f"被覆盖的边     : {len(per_edge):,} / {len(edges):,}"
          f"  ({len(per_edge)/len(edges)*100:.2f}%)")

    lp = OUT / f"{args.prefix}_charging_edge_links.csv"
    with open(lp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["poi_id", "poi_name", "edge_order", "distance_m", "edge_highway"])
        w.writerows(links)
    print(f"已写出 {lp}  ({lp.stat().st_size/1024/1024:.2f} MB)")

    cp = OUT / f"{args.prefix}_charging_edge_counts.csv"
    with open(cp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["edge_order", "charging_count", "nearest_distance_m"])
        for eo in sorted(per_edge):
            c, dd = per_edge[eo]
            w.writerow([eo, c, "" if dd == float("inf") else round(dd, 2)])
    print(f"已写出 {cp}  ({cp.stat().st_size/1024/1024:.2f} MB)")

    rep = {
        "prefix": args.prefix, "sqlite": Path(args.sqlite).name,
        "pois_csv": Path(args.pois).name, "radius_m": args.radius,
        "poi_total": len(rows), "poi_matched": matched,
        "link_count": len(links), "edges_total": len(edges),
        "edges_covered": len(per_edge),
        "edges_covered_ratio": round(len(per_edge) / len(edges), 5),
        "geometry_used": "wkt polyline",
    }
    (OUT / f"{args.prefix}_charging_match_report.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已写出 {OUT / f'{args.prefix}_charging_match_report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())