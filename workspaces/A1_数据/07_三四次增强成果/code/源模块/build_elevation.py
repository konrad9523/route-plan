"""从 Copernicus DEM 30m 提取高程与坡度（沿几何折线，不只用端点）。

为什么不能只用端点算坡度：
    山路的高差发生在中间，起点和终点的高差可能很小，但实际爬升 100 米。
    反过来，隧道/跨谷桥的两个端点都在山上，按端点算会得到荒谬的大坡度。
    所以沿 geometry_wkt 折线按固定间距采样，累加正负高差才是对的。

两步压制 DEM 噪声：
    1. 预计算 5x5 盒式平滑栅格（约 150 m 窗口），压掉建筑/树冠造成的像元跳变
    2. 折线按 --step 米重采样（默认 30 m），避免相邻顶点之间的噪声被当成地形起伏

产出：
    out/<prefix>_node_elevations.csv
    out/<prefix>_edge_slopes.csv
    out/<prefix>_elevation_report.json

用法：
    python build_elevation.py --sqlite <shenzhen.sqlite> --prefix shenzhen
    python build_elevation.py --sqlite <guangdong.sqlite> --prefix guangdong --smooth 2 --step 30
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

sys.stdout.reconfigure(encoding="utf-8")

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
DEM = HERE / "dem"

M_PER_DEG_LAT = 110_540.0
M_PER_DEG_LON = 111_320.0 * math.cos(math.radians(22.55))

S3 = ("https://copernicus-dem-30m.s3.amazonaws.com/"
      "Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM/"
      "Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM.tif")


def tile_path(lat: int, lon: int) -> Path:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    return DEM / f"{ns}{abs(lat):02d}{ew}{abs(lon):03d}.tif"


def tile_url(lat: int, lon: int) -> str:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    return S3.format(ns=ns, lat=abs(lat), ew=ew, lon=abs(lon))


def download_tile(lat: int, lon: int) -> Path | None:
    p = tile_path(lat, lon)
    if p.exists() and p.stat().st_size > 1_000_000:
        print(f"    {p.name} 已存在（{p.stat().st_size/1024/1024:.0f} MB）")
        return p
    print(f"    下载 {p.name} ...")
    try:
        req = urllib.request.Request(tile_url(lat, lon),
                                     headers={"User-Agent": "route-plan-research/1.0"})
        with urllib.request.urlopen(req, timeout=600) as r, open(p, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        print(f"      ✅ {p.stat().st_size/1024/1024:.0f} MB")
        return p
    except urllib.error.HTTPError as e:
        print(f"      （HTTP {e.code}，按无数据跳过）" if e.code == 404 else f"      ❌ HTTP {e.code}")
        p.unlink(missing_ok=True)
        return None
    except Exception as e:
        print(f"      ❌ {type(e).__name__}: {str(e)[:60]}")
        p.unlink(missing_ok=True)
        return None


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


def resample(pts, step: float):
    """按固定间距重采样折线，返回 [(lon, lat), ...]（至少含首尾点）。"""
    if not pts:
        return [pts]
    if len(pts) == 1:
        return list(pts)
    out = [pts[0]]
    acc = 0.0
    prev = pts[0]
    for cur in pts[1:]:
        dx = (cur[0] - prev[0]) * M_PER_DEG_LON
        dy = (cur[1] - prev[1]) * M_PER_DEG_LAT
        acc += math.hypot(dx, dy)
        if acc >= step:
            out.append(cur)
            acc = 0.0
        prev = cur
    if out[-1] != pts[-1]:
        out.append(pts[-1])
    return out


def main() -> int:
    global DEM

    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite", required=True)
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--dem-dir", default="")
    ap.add_argument("--smooth", type=int, default=2,
                    help="盒式平滑半径 k（窗口 (2k+1)² 像素）。默认 2 = 5x5 ≈150m")
    ap.add_argument("--step", type=float, default=30.0,
                    help="折线重采样间距（米）。默认 30")
    ap.add_argument("--no-edges", action="store_true")
    args = ap.parse_args()

    DEM = Path(args.dem_dir) if args.dem_dir else DEM
    DEM.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)

    from dem_reader import DemTile

    db = Path(args.sqlite)
    if not db.exists():
        print(f"❌ 找不到 {db}")
        return 1

    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        minx, maxx, miny, maxy, n_nodes = con.execute(
            "SELECT MIN(lon),MAX(lon),MIN(lat),MAX(lat),COUNT(*) FROM nodes").fetchone()
        n_edges = con.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        print(f"{db.name}: 节点 {n_nodes:,}  边 {n_edges:,}")
        print(f"  bbox lon {minx:.3f}~{maxx:.3f}  lat {miny:.3f}~{maxy:.3f}")

        tile_ids = [(la, lo)
                    for la in range(math.floor(miny), math.ceil(maxy))
                    for lo in range(math.floor(minx), math.ceil(maxx))]
        print(f"  需要 {len(tile_ids)} 块瓦片")

        # ---- 1. 下载并预计算平滑栅格 ----
        print("准备瓦片（下载 + 平滑）：")
        grids: list[tuple[DemTile, np.ndarray]] = []
        for la, lo in tile_ids:
            p = download_tile(la, lo)
            if not p:
                continue
            t = DemTile(p)
            g = t.box_mean(args.smooth) if args.smooth > 0 else t.data
            grids.append((t, g))
            print(f"      {p.name}: 平滑半径 {args.smooth}（窗口 {(2*args.smooth+1)**2} 像元）")
        print(f"  可用瓦片 {len(grids)} / {len(tile_ids)}")

        def lookup(lons, lats):
            """跨瓦片批量取高程。"""
            lons = np.asarray(lons, dtype=np.float64)
            lats = np.asarray(lats, dtype=np.float64)
            out = np.full(lons.shape, np.nan, dtype=np.float32)
            for t, g in grids:
                b = t.bbox()
                m = ((lons >= b[0]) & (lons <= b[2]) &
                     (lats >= b[1]) & (lats <= b[3]) & ~np.isfinite(out))
                if not m.any():
                    continue
                out[m] = t.elevation_batch_on(g, lons[m], lats[m])
            return out

        # ---- 2. 节点高程 ----
        print("提取节点高程：")
        node_rows = con.execute("SELECT node_id, lon, lat FROM nodes").fetchall()
        nlons = [r[1] for r in node_rows]
        nlats = [r[2] for r in node_rows]
        nelev = lookup(nlons, nlats)
        elev = {}
        for (nid, _, _), v in zip(node_rows, nelev):
            if v == v:
                elev[int(nid)] = float(v)
        print(f"  {len(elev):,} / {n_nodes:,} 个节点取到高程"
              f"（{len(elev)/max(n_nodes,1)*100:.1f}%）")

        npath = OUT / f"{args.prefix}_node_elevations.csv"
        with open(npath, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["node_id", "elevation_m"])
            for nid in sorted(elev):
                w.writerow([nid, round(elev[nid], 1)])
        print(f"  已写出 {npath}  ({npath.stat().st_size/1024/1024:.2f} MB)")

        if args.no_edges:
            print("（--no-edges，跳过坡度）")
            return 0

        # ---- 3. 边坡度（沿折线）----
        print(f"计算边坡度（折线重采样 {args.step:.0f} m）：")
        epath = OUT / f"{args.prefix}_edge_slopes.csv"
        n_calc = n_noel = n_nogeom = 0
        gains, grades, maxgrads = [], [], []
        with open(epath, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["edge_order", "highway", "length_m",
                        "elevation_start_m", "elevation_end_m",
                        "grade_pct", "elevation_gain_m", "elevation_loss_m",
                        "max_gradient_pct", "grade_flagged", "samples"])
            for eo, hw, length, wkt in con.execute(
                    "SELECT edge_order, highway, length_m, geometry_wkt FROM edges"):
                pts = parse_wkt(wkt or "")
                L = float(length or 0.0)
                if len(pts) < 2:
                    n_nogeom += 1
                    w.writerow([eo, hw or "", round(L, 1), "", "", "", "", "", "", "", 0])
                    continue
                rs = resample(pts, args.step)
                lons = [p[0] for p in rs]
                lats = [p[1] for p in rs]
                hs = lookup(lons, lats)
                if not np.isfinite(hs).all() or len(hs) < 2:
                    n_noel += 1
                    w.writerow([eo, hw or "", round(L, 1), "", "", "", "", "", "", "", len(rs)])
                    continue
                diffs = np.diff(hs.astype(np.float64))
                gain = float(diffs[diffs > 0].sum())
                loss = float(-diffs[diffs < 0].sum())
                net = float(hs[-1] - hs[0])
                # 净坡度只对长度 >= MIN_GRADE_LEN 的边有意义。
                # DEM 是 30m 分辨率，比它还短的边，"高差/长度" 放大的是像元噪声：
                # 一条 1.5m 的边只要两个端点落在相邻像元上，就能算出 99% 的坡。
                # 这类边按 0 处理（近似平坦），绝对高差很小，对累计能耗没有实质影响。
                MIN_GRADE_LEN = 30.0
                MAX_GRADE = 60.0
                if L >= MIN_GRADE_LEN:
                    grade = max(-MAX_GRADE, min(MAX_GRADE, net / L * 100.0))
                else:
                    grade = 0.0
                grade_flagged = 1 if L < MIN_GRADE_LEN else 0
                # 相邻采样点之间的局部坡度（用于识别陡坡段）
                # 只统计长度 >= MIN_SEG 的段：末尾补的点可能和前一点只差几米，
                # 在 30m DEM 上那是噪声，不是地形。不设阈值会算出 174% 这种值。
                MIN_SEG = 20.0
                seg = []
                for i in range(len(rs) - 1):
                    dd = math.hypot((rs[i+1][0]-rs[i][0]) * M_PER_DEG_LON,
                                    (rs[i+1][1]-rs[i][1]) * M_PER_DEG_LAT)
                    if dd >= MIN_SEG:
                        seg.append(abs(float(diffs[i])) / dd * 100.0)
                mx = max(seg) if seg else 0.0
                n_calc += 1
                gains.append(gain)
                grades.append(grade)
                maxgrads.append(mx)
                w.writerow([eo, hw or "", round(L, 1), round(float(hs[0]), 1),
                            round(float(hs[-1]), 1), round(grade, 2),
                            round(gain, 1), round(loss, 1), round(mx, 2), grade_flagged, len(rs)])
        print(f"  已写出 {epath}  ({epath.stat().st_size/1024/1024:.2f} MB)")

        def pctl(v, q):
            v = sorted(v)
            return v[min(int(len(v) * q), len(v) - 1)] if v else 0.0

        print()
        print(f"  算了坡度 {n_calc:,}  高程缺失 {n_noel:,}  无几何 {n_nogeom:,}")
        if grades:
            print(f"  净坡度 grade_pct   p10 {pctl(grades,0.1):+.2f}%  中位 {pctl(grades,0.5):+.2f}%  "
                  f"p90 {pctl(grades,0.9):+.2f}%  p99 {pctl(grades,0.99):+.2f}%")
            print(f"  局部最大坡度       p50 {pctl(maxgrads,0.5):.2f}%  p90 {pctl(maxgrads,0.9):.2f}%  "
                  f"p99 {pctl(maxgrads,0.99):.2f}%  max {max(maxgrads):.1f}%")
            print(f"  单边累计爬升       p50 {pctl(gains,0.5):.1f} m  p90 {pctl(gains,0.9):.1f} m  "
                  f"p99 {pctl(gains,0.99):.1f} m  max {max(gains):.1f} m")

        rep = {
            "prefix": args.prefix, "sqlite": db.name,
            "smooth_radius_px": args.smooth, "resample_step_m": args.step,
            "nodes_total": n_nodes, "nodes_with_elevation": len(elev),
            "edges_total": n_edges, "edges_with_slope": n_calc,
            "edges_missing_elevation": n_noel, "edges_no_geometry": n_nogeom,
            "tiles_used": [t.path.name for t, _ in grids],
            "grade_p50_pct": round(pctl(grades, 0.5), 2) if grades else None,
            "grade_p99_pct": round(pctl(grades, 0.99), 2) if grades else None,
            "max_gradient_p99_pct": round(pctl(maxgrads, 0.99), 2) if maxgrads else None,
            "gain_p99_m": round(pctl(gains, 0.99), 1) if gains else None,
        }
        (OUT / f"{args.prefix}_elevation_report.json").write_text(
            json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"  报告 {OUT / f'{args.prefix}_elevation_report.json'}")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())