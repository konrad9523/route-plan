#[AI]
# 三地多时段速度质量整理：原CSV和SQLite只读，输出可回写的长表/冲突清单/验收JSON
from pathlib import Path
from collections import defaultdict, Counter
from datetime import datetime
import csv, hashlib, json, math, statistics

# ===== 可人工调整的筛选参数 =====
MIN_SAMPLE_PTS = 5            # 组员建议值：单条记录至少5个折线命中点
CONFLICT_THRESHOLD_KMH = 10.0 # 两个均合格的来源差异超过该值时，不自动选用
MIN_VALID_SPEED_KMH = 0.0
MAX_VALID_SPEED_KMH = 130.0
# CSV需放在项目里；若已有更具体的目录，填目录路径；None=在项目内自动搜索
INPUT_DIR = None
EXPECTED = {
    "nanshan": {"nodes": 13357, "edges": 27893,
                "sqlite_sha256": "1b94be80c5a7b9a19e7dcf47e47f9f54a9f5001752f4e1052be21dbb7a0279ff"},
    "shenzhen": {"nodes": 85709, "edges": 176971,
                 "sqlite_sha256": "d9b9a750ae3c3a275f531047f063cea6b6639d2c3dfa28f075479287d3177777"},
    "guangdong": {"nodes": 1072749, "edges": 2302459,
                  "sqlite_sha256": "e68e47ab0b2a20f9d10c04adcb197ddd2b42783a4902d50af51fbb9b29a1e2fe"},
}
REQUIRED = ["edge_order", "slot_label", "taken_at", "speed_kmh",
            "speed_p90_kmh", "sample_pts", "traffic_status", "source", "round_tag"]

def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for c in iter(lambda: f.read(8*1024*1024), b""):
            h.update(c)
    return h.hexdigest()

def discover_base():
    rel = Path("workspaces")/"A1_数据"/"01_路网清单"
    for start in [Path.cwd(), Path.cwd().resolve()]:
        for parent in [start, *start.parents]:
            if (parent/rel).is_dir():
                return (parent/rel).resolve()
            if parent.name == "01_路网清单" and (parent/"sqlite_new_version").is_dir():
                return parent.resolve()
    raise FileNotFoundError("请在 route-plan-main 项目内运行，找不到 workspaces/A1_数据/01_路网清单")

BASE = discover_base()
search_root = Path(INPUT_DIR).expanduser().resolve() if INPUT_DIR else BASE
runid = datetime.now().strftime("%Y%m%d_%H%M%S")
OUT = BASE/"dem_poi"/"06_时段速度清洗与验收"/("run_"+runid)
if OUT.exists():
    raise FileExistsError(OUT)
OUT.mkdir(parents=True)
print("路网数据目录：", BASE)
print("清洗输出目录：", OUT)

def find_csv(region):
    names = (f"{region}_timeslot_edge_speed.csv",
             f"{region}_timeslot_edge_speed(1).csv")
    matches = [p for p in search_root.rglob("*.csv") if p.name in names]
    # 避免自动选择不同版本的同名文件
    if len(matches) != 1:
        raise FileNotFoundError(
            f"{region}: 查到 {len(matches)} 份源时段速度文件：{matches[:8]}。"
            "请将三份源CSV单独放入 dem_poi/06_时段速度原始数据/，"
            "并在Cell开头设置 INPUT_DIR 为该文件夹。")
    return matches[0]

def read_groups(path, region):
    groups=defaultdict(list)
    flags=Counter()
    status_cnt=Counter()
    source_cnt=Counter()
    slot_cnt=Counter()
    source_key=set()
    n=0
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        rdr=csv.DictReader(f)
        if not rdr.fieldnames or not set(REQUIRED).issubset(rdr.fieldnames):
            raise ValueError(f"{path.name}字段缺失：{set(REQUIRED)-set(rdr.fieldnames or [])}")
        for lineno, r in enumerate(rdr,2):
            n+=1
            try:
                e=int(r["edge_order"]); speed=float(r["speed_kmh"]); pts=int(r["sample_pts"])
                avg=float(r["speed_p90_kmh"])
            except (TypeError, ValueError):
                raise ValueError(f"{path.name}第{lineno}行编号/速度/样本数量不可解析")
            if not (0<=e<EXPECTED[region]["edges"]):
                raise ValueError(f"{path.name}第{lineno}行边编号{e}超出路网范围")
            if not (math.isfinite(speed) and math.isfinite(avg) and math.isfinite(pts)):
                raise ValueError(f"{path.name}第{lineno}行出现NaN/Inf")
            if pts<0:
                raise ValueError(f"{path.name}第{lineno}行采样点数为负")
            if not (MIN_VALID_SPEED_KMH < speed <= MAX_VALID_SPEED_KMH):
                flags["speed_out_of_range"]+=1
            slot=r["slot_label"].strip()
            taken_at=r["taken_at"].strip()
            if not slot or not taken_at:
                raise ValueError(f"{path.name}第{lineno}行时段/采集时间缺失")
            src=r["source"].strip()
            sourcekey=(e,slot,taken_at,src)
            if sourcekey in source_key:
                flags["duplicate_within_same_source"]+=1
            source_key.add(sourcekey)
            key=(e,slot,taken_at)
            groups[key].append({
                "speed":speed,"avg":avg,"pts":pts,"status":r["traffic_status"].strip(),
                "source":src,"round_tag":r["round_tag"].strip(),
                "valid":(pts>=MIN_SAMPLE_PTS and MIN_VALID_SPEED_KMH<speed<=MAX_VALID_SPEED_KMH)
            })
            status_cnt[r["traffic_status"].strip() or "(empty)"]+=1
            source_cnt[src]+=1
            slot_cnt[slot]+=1
    return groups, n, flags, status_cnt, source_cnt, slot_cnt

cols=["edge_order","slot_label","taken_at","speed_kmh_selected",
      "usable","quality_status","sample_pts_selected","observation_count",
      "source_used","speed_spread_kmh","traffic_status","round_tags"]
conf_cols=["edge_order","slot_label","taken_at","speed_diff_kmh",
           "source_a","speed_a","sample_pts_a","source_b","speed_b","sample_pts_b",
           "both_qualified"]
all_reports={}
for region in ("nanshan","shenzhen","guangdong"):
    print(f"\n[{region}] 读取源CSV...", flush=True)
    src=find_csv(region)
    src_hash=sha256(src)
    groups, n, issues, statuses, sources, slots=read_groups(src,region)
    region_out=OUT/region
    region_out.mkdir()
    chosen_path=region_out/"edge_speed_timeslot_candidate_unique.csv"
    conflict_path=region_out/"edge_speed_timeslot_conflicts.csv"
    result_count=Counter()
    kept_unique_edges=set()
    dup_group=0
    speed_conflict=0
    conflict_any=0
    with chosen_path.open("w",encoding="utf-8-sig",newline="") as cf, \
         conflict_path.open("w",encoding="utf-8-sig",newline="") as ff:
        cw=csv.writer(cf);cw.writerow(cols)
        fw=csv.writer(ff);fw.writerow(conf_cols)
        for (eid,slot,ts),rows in sorted(groups.items()):
            if len(rows)>1:
                dup_group+=1
                if len(rows)!=2:
                    issues["more_than_two_observations_same_edge_slot"]+=1
                # 每个来源的信息都保留在原CSV中；这里只生成唯一候选结果
            valid=[r for r in rows if r["valid"]]
            spread = (max(r["speed"] for r in rows)-min(r["speed"] for r in rows)) if len(rows)>1 else 0.0
            if len(rows)>1 and spread>CONFLICT_THRESHOLD_KMH:
                conflict_any+=1
                a,b=rows[0],rows[1]
                fw.writerow([eid,slot,ts,round(spread,2),
                             a["source"],a["speed"],a["pts"],
                             b["source"],b["speed"],b["pts"],
                             int(len(valid)>=2)])
            if len(valid)==0:
                speed_out="";pts_out="";status="";source_used=""
                quality="insufficient_or_invalid";usable=0
            elif len(valid)==1:
                r=valid[0];speed_out=round(r["speed"],3);pts_out=r["pts"]
                status=r["status"];source_used=r["source"]
                quality="single_qualified_observation";usable=1
            elif len(valid)==2 and (max(r["speed"] for r in valid)-min(r["speed"] for r in valid))<=CONFLICT_THRESHOLD_KMH:
                speed_out=round(statistics.median([r["speed"] for r in valid]),3)
                pts_out=sum(r["pts"] for r in valid)
                status=valid[0]["status"] if valid[0]["status"]==valid[1]["status"] else ""
                source_used="+".join(sorted(set(r["source"] for r in valid)))
                quality="two_sources_compatible_median";usable=1
            else:
                speed_out="";pts_out="";status="";source_used="+".join(sorted(set(r["source"] for r in valid)))
                quality="qualified_sources_disagree";usable=0
                speed_conflict+=1
            cw.writerow([eid,slot,ts,speed_out,usable,quality,pts_out,
                         len(rows),source_used,round(spread,2),status,
                         "|".join(sorted(set(r["round_tag"] for r in rows)))])
            result_count[quality]+=1
            if usable:
                kept_unique_edges.add(eid)
    sqlite_path=BASE/"sqlite_new_version"/f"{region}.sqlite"
    sqlite_verdict="MISSING"
    sqlite_hash=None
    if sqlite_path.is_file():
        sqlite_hash=sha256(sqlite_path)
        sqlite_verdict=("MATCH" if sqlite_hash==EXPECTED[region]["sqlite_sha256"] else "MISMATCH")
    result="NEEDS_REVIEW" if sqlite_verdict!="MATCH" or issues or speed_conflict else "PASS"
    report=dict(region=region,result=result,
        source_csv_path=str(src),source_csv_sha256=src_hash,
        source_sqlite_path=str(sqlite_path),source_sqlite_sha256=sqlite_hash,
        source_sqlite_version_check=sqlite_verdict,
        total_rows=n,unique_edge_slot_time=len(groups),unique_observed_edges=len(set(k[0] for k in groups)),
        rows_with_duplicate_key=n-len(groups),duplicate_groups=dup_group,
        duplicate_speed_difference_gt_10_kmh=conflict_any,
        qualified_source_conflict_groups=speed_conflict,
        selected_usable_edge_slot_time=sum(v for k,v in result_count.items()
                                           if k in ("single_qualified_observation","two_sources_compatible_median")),
        selected_usable_unique_edges=len(kept_unique_edges),
        selected_usable_edge_coverage_ratio=round(len(kept_unique_edges)/EXPECTED[region]["edges"],6),
        decisions=dict(result_count),issues=dict(issues),
        source_counts=dict(sources),slot_counts=dict(slots),traffic_status_counts=dict(statuses),
        settings=dict(min_sample_pts=MIN_SAMPLE_PTS,conflict_threshold_kmh=CONFLICT_THRESHOLD_KMH,
                      speed_max_kmh=MAX_VALID_SPEED_KMH,
                      interpretation="时段速度是导航API预计距离/耗时推算，非车辆GPS实测"),
        output_files_sha256={
            chosen_path.name:sha256(chosen_path),
            conflict_path.name:sha256(conflict_path)},
        notes=[
            "不修改原CSV和SQLite，原始corridor/grid各轮观测完整保留",
            "选用值为候选速度；冲突或低样本的边回退到SQLite原有基础速度",
            "两来源都合格且相差不超过阈值时使用无权中位数，不将折线点数视为独立车速样本",
            "traffic_status为空保持为空；speed_p90_kmh原列按提供说明为均值，不能当作P90",
            "请在最终入库前人工确认冲突阈值、速度来源匹配、OSM edge_order版本以及外部数据许可"]
    )
    (region_out/"timeslot_speed_validation.json").write_text(
        json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    all_reports[region]=report
    print(f"  原记录{n:,}；重复键{n-len(groups):,}；可选用边时段{report['selected_usable_edge_slot_time']:,}"
          f"；有效覆盖道路{len(kept_unique_edges):,}；可信记录冲突{speed_conflict:,}",flush=True)
    print(f"  SQLite版本：{sqlite_verdict}；验收：{result}",flush=True)
overall={"result":"NEEDS_REVIEW" if any(v["result"]!="PASS" for v in all_reports.values()) else "PASS",
         "regions":all_reports}
(OUT/"timeslot_speed_summary.json").write_text(
    json.dumps(overall,ensure_ascii=False,indent=2),encoding="utf-8")
print("\n输出总报告：",OUT/"timeslot_speed_summary.json")
print("本Cell只读原始CSV和SQLite，未写回任何数据库。")