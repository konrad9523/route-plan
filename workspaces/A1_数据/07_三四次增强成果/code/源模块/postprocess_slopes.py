"""对已生成的坡度 CSV 应用统一的可靠性规则（幂等）。

规则：
    1. 长度 < 30 m 的边，净坡度没有意义（DEM 是 30m 分辨率，
       更短的边"高差/长度"放大的是像元噪声），grade_pct 归 0，
       grade_flagged 置 1
    2. |grade_pct| 上限 60%（超过这个值的公路不存在）
    3. 缺 grade_flagged 列时补上

为什么单独做一步：
    广东有 230 万条边，重新跑一次 DEM 采样要几十分钟。
    规则只改 CSV，几秒就能完成。

用法：
    python postprocess_slopes.py --prefix nanshan
    python postprocess_slopes.py --prefix guangdong
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
HERE = Path(__file__).resolve().parent
OUT = HERE / "out"

MIN_GRADE_LEN = 30.0
MAX_GRADE = 60.0
# 每公里累计爬升超过这个值就认为不可信。
# 广东最陡的山区公路也就 60-80 m/km（相当于持续 6-8% 坡），
# 超过 150 m/km 必然是 DEM 噪声在密集采样上累积出来的。
MAX_GAIN_PER_KM = 150.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", required=True)
    args = ap.parse_args()

    p = OUT / f"{args.prefix}_edge_slopes.csv"
    if not p.exists():
        print(f"❌ 找不到 {p}")
        return 1

    rows = list(csv.DictReader(open(p, encoding="utf-8-sig")))
    print(f"{p.name}: {len(rows):,} 行")

    cols = list(rows[0].keys()) if rows else []
    for extra in ("grade_flagged", "gain_flagged"):
        if extra not in cols:
            cols.append(extra)

    n_short = n_capped = n_missing = 0
    n_gain_bad = n_maxgrad = 0
    for r in rows:
        g = r.get("grade_pct") or ""
        try:
            L = float(r.get("length_m") or 0)
        except (TypeError, ValueError):
            L = 0.0
        if not g:
            r["grade_flagged"] = ""
            r["gain_flagged"] = ""
            n_missing += 1
            continue
        try:
            v = float(g)
        except ValueError:
            r["grade_flagged"] = ""
            r["gain_flagged"] = ""
            n_missing += 1
            continue

        # ---- 净坡度 ----
        if L < MIN_GRADE_LEN:
            r["grade_pct"] = "0.0"
            r["grade_flagged"] = "1"
            n_short += 1
        else:
            if abs(v) > MAX_GRADE:
                v = MAX_GRADE if v > 0 else -MAX_GRADE
                r["grade_pct"] = f"{v:.2f}"
                n_capped += 1
            r["grade_flagged"] = "0"

        # ---- 局部最大坡度同样封顶 ----
        mg = r.get("max_gradient_pct") or ""
        if mg:
            try:
                mv = float(mg)
                if mv > MAX_GRADE:
                    r["max_gradient_pct"] = f"{MAX_GRADE:.2f}"
                    n_maxgrad += 1
            except ValueError:
                pass

        # ---- 累计爬升可信度 ----
        gn = r.get("elevation_gain_m") or ""
        try:
            gv = float(gn) if gn else 0.0
        except ValueError:
            gv = 0.0
        if L > 1.0:
            per_km = gv / (L / 1000.0)
            if per_km > MAX_GAIN_PER_KM:
                r["gain_flagged"] = "1"
                n_gain_bad += 1
            else:
                r["gain_flagged"] = "0"
        else:
            r["gain_flagged"] = "0"

    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    print(f"  长度 <{MIN_GRADE_LEN:.0f}m 净坡归零   : {n_short:,}")
    print(f"  |净坡| >{MAX_GRADE:.0f}% 截断        : {n_capped:,}")
    print(f"  局部坡度 >{MAX_GRADE:.0f}% 截断      : {n_maxgrad:,}")
    print(f"  爬升 >{MAX_GAIN_PER_KM:.0f} m/km 标记 : {n_gain_bad:,}")
    print(f"  无坡度的行             : {n_missing:,}")
    print(f"  已重写 {p}  ({p.stat().st_size/1024/1024:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())