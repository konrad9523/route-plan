#[AI]
# A1 深圳/南山速度补采30分钟版：OD缺口优先 -> 真实API查询 -> WGS84有向道路匹配 -> 9列CSV
# 约束：同一时段去除已成功查询OD、按南山/深圳各15分钟停止、记录真实新增合格边；不写回SQLite。
# 核心：只读原SQLite与旧速度CSV；独立保存增量；不保存API Key、不覆盖旧CSV、不更新SQLite。
# 依赖：Python 3.10+标准库；复用上游 amap_route.py 的 v5/v3 请求和step归一化。
from __future__ import annotations
import csv, getpass, hashlib, heapq, importlib.util, json, math, random, sqlite3, statistics, time
from collections import defaultdict, Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# ========================= 手动配置 =========================
MODE = 'preview'                 # 默认零API检查；确认具备数据权限、Key和正确时间后才可改为 collect
REGIONS = ('shenzhen',)          # 本批只采深圳，不生成南山OD
RUN_ID = 'speed_round_05_long_corridor_pilot_noon'  # 新批次；跨日期或时段应另建RUN_ID
TARGET_SLOT = 'noon'             # 中国时间10:00–17:00；若改时段必须重新生成对应OD方案
MAX_REQUESTS_PER_REGION = 50     # 本批硬上限为50次真实请求
COLLECT_MINUTES_PER_REGION = 25.0  # 时间上限（达到任何限制都提前停）
API_REQUEST_TIMEOUT_MARGIN_S = 35
SKIP_PREVIOUS_ROUNDS_SAME_SLOT = True
PRINT_EVERY_N_REQUESTS = 5
API_VERSION = 'v5'
ROUTE_STRATEGY = 'fastest'
SECONDS_BETWEEN_CALLS = 1.2
MATCH_RADIUS_M = 35.0
MIN_DIRECTION_COS = 0.2
SAMPLE_PTS_QUALITY = 5
CONFIRM_DERIVED_DATA_RIGHTS = False  # 获得相关路线和交通内容的存储/衍生使用许可之后自行改为True
# OD_INPUT_PATH留空时，自动寻找 dem_poi/12_深圳OD采样优化 内唯一的前50条长走廊文件。
# 如找到多份请填入完整的本地路径，避免自动挑错。
OD_INPUT_PATH = None
SPEED_CSV_DIR = None
AMAP_ROUTE_PY = None
EXPECTED_SQLITE_SHA256 = 'd9b9a750ae3c3a275f531047f063cea6b6639d2c3dfa28f075479287d3177777'
EXPECTED_OD_SHA256 = 'f66eb718528620203c968c7cd2d94329fb88c89894f170fc15f25003b000b120'
NEAR_DUP_RADIUS_M = 150.0
HISTORY_ROUNDS = ('speed_round_01','speed_round_02','speed_round_03','speed_round_04')
# ==========================================================


def find_base():
    rel = Path('workspaces')/'A1_数据'/'01_路网清单'
    for start in (Path.cwd(), Path(__file__).resolve().parent if '__file__' in globals() else Path.cwd()):
        for parent in (start, *start.parents):
            if (parent/rel).is_dir(): return (parent/rel).resolve()
            if parent.name == '01_路网清单' and (parent/'sqlite_new_version').is_dir(): return parent.resolve()
    raise FileNotFoundError('找不到 workspaces/A1_数据/01_路网清单；请把Notebook放在route-plan-main项目内运行')

BASE = find_base()
ROOT = BASE/'dem_poi'/'07_增量时段速度采集'/RUN_ID
ROOT.mkdir(parents=True,exist_ok=True)


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda:f.read(8*1024*1024),b''):h.update(b)
    return h.hexdigest()


def find_speed(region):
    if SPEED_CSV_DIR:
        p=Path(SPEED_CSV_DIR)/f'{region}_timeslot_edge_speed.csv'
    else:
        p=BASE/'dem_poi'/'03_时段速度'/'03_时段速度'/f'{region}_timeslot_edge_speed.csv'
    if not p.is_file():raise FileNotFoundError(f'找不到原始速度文件: {p}')
    return p


def resolve_od_input():
    if OD_INPUT_PATH:
        p=Path(OD_INPUT_PATH).expanduser()
    else:
        d=BASE/'dem_poi'/'12_深圳OD采样优化'
        paths=sorted(d.rglob('OD方案_long_corridor_前50条试采候选.csv')) if d.is_dir() else []
        if len(paths)!=1:
            raise FileNotFoundError(f'需唯一的长走廊前50候选文件；找到{len(paths)}份。请设置OD_INPUT_PATH。候选路径: {paths[:5]}')
        p=paths[0]
    if not p.is_file():raise FileNotFoundError(f'OD文件不存在: {p}')
    actual_sha=sha(p)
    if actual_sha!=EXPECTED_OD_SHA256:
        raise ValueError(f'候选OD文件版本与已审查的前50条不一致: {p}; sha={actual_sha}')
    return p.resolve()


def _qualified_csv(csvpath, region, all_covered, slot_covered):
    count=0
    with csvpath.open('r',encoding='utf-8-sig',newline='') as f:
        r=csv.DictReader(f)
        needed={'edge_order','sample_pts','speed_kmh','slot_label'}
        if not needed.issubset(set(r.fieldnames or [])):
            raise ValueError(f'速度文件列不齐: {csvpath}, 缺少 {needed-set(r.fieldnames or [])}')
        for row in r:
            count+=1
            try:
                eo=int(row['edge_order']);pts=int(row['sample_pts']);sp=float(row['speed_kmh'])
                if pts>=SAMPLE_PTS_QUALITY and math.isfinite(sp) and 0<sp<=130:
                    all_covered.add(eo)
                    if row['slot_label']==TARGET_SLOT:slot_covered.add(eo)
            except (ValueError,TypeError):pass
    return count


def historical_coverage(region, original_csv):
    all_covered=set();slot_covered=set();sources=[]
    n=_qualified_csv(original_csv,region,all_covered,slot_covered)
    sources.append({'path':str(original_csv),'sha256':sha(original_csv),'rows':n})
    for rid in HISTORY_ROUNDS:
        p=BASE/'dem_poi'/'07_增量时段速度采集'/rid/region/f'{region}_timeslot_edge_speed_INCREMENT.csv'
        if not p.is_file():raise FileNotFoundError(f'不能漏读历史批次: {p}')
        n=_qualified_csv(p,region,all_covered,slot_covered)
        sources.append({'path':str(p),'sha256':sha(p),'rows':n})
    return all_covered,slot_covered,sources


def hist_successful_od_pairs(region):
    out=[]
    for rid in HISTORY_ROUNDS:
        folder=BASE/'dem_poi'/'07_增量时段速度采集'/rid/region
        plan=folder/'od_plan.csv';progress=folder/'od_progress.csv'
        meta=folder/'round_meta.json'
        if not (plan.is_file() and progress.is_file() and meta.is_file()):
            raise FileNotFoundError(f'历史批次OD计划、进度或元数据缺失: {folder}')
        info=json.loads(meta.read_text(encoding='utf-8'))
        if info.get('source_sqlite_sha256')!=EXPECTED_SQLITE_SHA256:
            raise ValueError(f'历史批次路网SHA不一致: {meta}')
        with plan.open(encoding='utf-8-sig',newline='') as f:
            plans={r['od_id']:r for r in csv.DictReader(f)}
        with progress.open(encoding='utf-8-sig',newline='') as f:
            for r in csv.DictReader(f):
                if r.get('status')!='ok' or r.get('od_id') not in plans:continue
                try:
                    tm=datetime.fromisoformat(r['taken_at'])
                    if traffic_slot(tm)!=TARGET_SLOT:continue
                    item=plans[r['od_id']]
                    a=tuple(map(float,item['origin_gcj'].split(',')))
                    b=tuple(map(float,item['destination_gcj'].split(',')))
                    out.append((a,b))
                except (KeyError,TypeError,ValueError):pass
    return out


def plan_region(region, dbpath, speedfile, folder):
    source_sha=sha(dbpath)
    if source_sha!=EXPECTED_SQLITE_SHA256:
        raise ValueError(f'深圳SQLite的SHA256与离线预览不一致。当前={source_sha}；预期={EXPECTED_SQLITE_SHA256}')
    input_csv=resolve_od_input()
    required=['od_id','origin_gcj','destination_gcj','target_edge_order','partner_edge_order','approx_distance_m']
    with input_csv.open(encoding='utf-8-sig',newline='') as f:
        rd=csv.DictReader(f)
        if list(rd.fieldnames or []) != required:
            raise ValueError(f'前50试采CSV列顺序不符: {rd.fieldnames}')
        od=list(rd)
    if len(od)!=50:raise ValueError(f'前50候选必须恰好50条，实际{len(od)}条')
    if len({r['od_id'] for r in od})!=50:raise ValueError('候选OD ID重复')
    seen_pairs=set();target_orders=[];ods_xy=[]
    for r in od:
        try:
            a=tuple(map(float,r['origin_gcj'].split(',')))
            b=tuple(map(float,r['destination_gcj'].split(',')))
            eo=int(r['target_edge_order']);int(r['partner_edge_order']);float(r['approx_distance_m'])
            if len(a)!=2 or len(b)!=2:raise ValueError('起终点坐标必须各含两个数')
            if not all(math.isfinite(v) for v in (*a,*b)):raise ValueError('有非有限坐标')
            if not (113<=a[0]<=115 and 22<=a[1]<=24 and 113<=b[0]<=115 and 22<=b[1]<=24):
                raise ValueError('坐标明显超出深圳区域')
            key=(a,b)
            if key in seen_pairs:raise ValueError('本批候选OD完全重复')
            seen_pairs.add(key);target_orders.append(eo);ods_xy.append(key)
        except (TypeError,ValueError,AssertionError) as ex:
            raise ValueError(f'OD文件有无效记录: {r}') from ex
    if len(set(target_orders)) != 50:raise ValueError('本批50条目标边存在重复')
    road=sqlite3.connect(f'{dbpath.as_uri()}?mode=ro',uri=True)
    try:
        missing=[eo for eo in target_orders if road.execute('SELECT 1 FROM edges WHERE edge_order=?',(eo,)).fetchone() is None]
    finally:road.close()
    if missing:raise ValueError(f'OD目标边不属于已核对的路网: {missing[:10]}')
    historical=hist_successful_od_pairs(region)
    overlaps=[]
    for i,(a,b) in enumerate(ods_xy):
        for c,d in historical:
            if geo_dist_m(a,c)<=NEAR_DUP_RADIUS_M and geo_dist_m(b,d)<=NEAR_DUP_RADIUS_M:
                overlaps.append(od[i]['od_id']);break
        for j in range(i):
            c,d=ods_xy[j]
            if geo_dist_m(a,c)<=NEAR_DUP_RADIUS_M and geo_dist_m(b,d)<=NEAR_DUP_RADIUS_M:
                overlaps.append(od[i]['od_id']);break
    if overlaps:raise ValueError(f'存在与历史同一时段或本批的150米近似重复OD: {sorted(set(overlaps))}')
    covered,slot_covered,hist_sources=historical_coverage(region,speedfile)
    output_plan=folder/'od_plan.csv';meta_path=folder/'round_meta.json'
    current_sha=sha(input_csv)
    if output_plan.exists() and sha(output_plan)!=current_sha:
        raise ValueError('当前RUN_ID已有不同的OD计划，禁止覆盖；请换新RUN_ID')
    if meta_path.exists():
        old=json.loads(meta_path.read_text(encoding='utf-8'))
        if old.get('source_sqlite_sha256')!=source_sha or old.get('source_od_sha256')!=current_sha:
            raise ValueError('当前RUN_ID已有不同来源，禁止混用历史批次')
    else:
        meta={'region':region,'strategy':'长走廊补缺','target_slot':TARGET_SLOT,
              'source_sqlite_sha256':source_sha,'source_od_csv':str(input_csv),
              'source_od_sha256':current_sha,'od_count':len(od),
              'history_sources':hist_sources,'old_qualified_all_edges':len(covered),
              'old_qualified_slot_edges':len(slot_covered),
              'historical_same_slot_success_ods':len(historical),
              'old_near_duplicate_ods':0,
              'preflight_time_china':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds')}
        meta_path.write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
    if not output_plan.exists():
        output_plan.write_bytes(input_csv.read_bytes())
    print(f'[{region}] 已导入50组外部优化OD（不重新生成）；历史同一时段成功OD={len(historical)}，本批近似重复=0')
    print(f'[{region}] 历史合格全时段边={len(covered):,}，{TARGET_SLOT}时段边={len(slot_covered):,}')
    return od,covered


def wgs_to_gcj(lon,lat):
    # 通用GCJ02近似转换；不是高德提供的官方定位服务。
    if not (72.004 <= lon <= 137.8347 and .8293 <= lat <= 55.8271):return lon,lat
    x=lon-105.0;y=lat-35.0
    dl=-100+2*x+3*y+.2*y*y+.1*x*y+.2*math.sqrt(abs(x))
    dl+=(20*math.sin(6*x*math.pi)+20*math.sin(2*x*math.pi))*2/3
    dl+=(20*math.sin(y*math.pi)+40*math.sin(y/3*math.pi))*2/3
    dl+=(160*math.sin(y/12*math.pi)+320*math.sin(y*math.pi/30))*2/3
    dn=300+x+2*y+.1*x*x+.1*x*y+.1*math.sqrt(abs(x))
    dn+=(20*math.sin(6*x*math.pi)+20*math.sin(2*x*math.pi))*2/3
    dn+=(20*math.sin(x*math.pi)+40*math.sin(x/3*math.pi))*2/3
    dn+=(150*math.sin(x/12*math.pi)+300*math.sin(x/30*math.pi))*2/3
    rad=lat/180*math.pi
    magic=1-.00669342162296594323*math.sin(rad)**2
    sm=math.sqrt(magic)
    dlat=(dl*180)/((6335552.717000426/(magic*sm))*math.pi)
    dlon=(dn*180)/((6378245.0/sm)*math.cos(rad)*math.pi)
    return lon+dlon,lat+dlat


def gcj_to_wgs(lon,lat):
    if not (72.004 <= lon <= 137.8347 and .8293 <= lat <= 55.8271):return lon,lat
    x,y=lon,lat
    for _ in range(3):
        gx,gy=wgs_to_gcj(x,y)
        x+=lon-gx;y+=lat-gy
    return x,y


def geo_dist_m(a,b):
    km_lat=110540.0;km_lon=111320*math.cos(math.radians((a[1]+b[1])/2))
    return math.hypot((a[0]-b[0])*km_lon,(a[1]-b[1])*km_lat)


def road_priority(h):
    h=str(h).lower()
    if any(k in h for k in ('primary','secondary','trunk')):return 6
    if 'tertiary' in h:return 4
    if 'motorway' in h:return 3
    return 1


def parse_wkt(s):
    if not s:return []
    i=s.find('(');j=s.rfind(')')
    if i<0 or j<i or not s[:i].strip().upper().endswith('LINESTRING'):return []
    out=[]
    for part in s[i+1:j].split(','):
        xy=part.strip().split()
        if len(xy)>=2:
            try:out.append((float(xy[0]),float(xy[1])))
            except ValueError:pass
    return out


def build_index(dbpath, indexfile, source_sha):
    if indexfile.exists():
        db=sqlite3.connect(indexfile)
        try:
            stamp=db.execute('SELECT value FROM settings WHERE key=?',('source_sha256',)).fetchone()
            if stamp and stamp[0]==source_sha:return db
        except sqlite3.DatabaseError:pass
        db.close()
        raise ValueError('原SQLite版本与已有空间索引不符；请另建RUN_ID，不覆盖旧索引')
    db=sqlite3.connect(indexfile)
    try:
        db.executescript('''CREATE VIRTUAL TABLE edge_box USING rtree(edge_order,minlon,maxlon,minlat,maxlat);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);''')
        road=sqlite3.connect(f'{dbpath.as_uri()}?mode=ro',uri=True)
        try:
            query='''SELECT e.edge_order,e.geometry_wkt,a.lon,a.lat,b.lon,b.lat FROM edges e
                 JOIN nodes a ON e.from_node=a.node_id JOIN nodes b ON e.to_node=b.node_id'''
            buffer=[];n=0
            for eo,wkt,x1,y1,x2,y2 in road.execute(query):
                pts=parse_wkt(wkt) or [(x1,y1),(x2,y2)]
                xs=[p[0] for p in pts];ys=[p[1] for p in pts]
                if not xs:continue
                buffer.append((int(eo),min(xs),max(xs),min(ys),max(ys)))
                if len(buffer)>=10000:
                    db.executemany('INSERT INTO edge_box VALUES (?,?,?,?,?)',buffer);db.commit();buffer.clear()
                n+=1
            if buffer:db.executemany('INSERT INTO edge_box VALUES (?,?,?,?,?)',buffer)
            db.execute('INSERT INTO settings VALUES (?,?)',('source_sha256',source_sha))
            db.commit()
        finally:road.close()
        print('  已构建只读匹配用的独立R-tree边界索引：',n)
        return db
    except Exception:
        db.close()
        if indexfile.exists():indexfile.unlink()
        raise


def nearest_on_line(p,pts,olon,olat,cos_dir):
    # p in WGS84；折线按 from_node -> to_node 方向，返回最近距离及行驶方向余弦
    x,y=p;lonfac=111320*math.cos(math.radians(y));latfac=110540
    vx,vy=cos_dir;vnorm=math.hypot(vx,vy)
    if vnorm<1e-4:return 1e10,-1
    if len(pts)<2:return 1e10,-1
    if geo_dist_m(pts[-1],(olon,olat))<geo_dist_m(pts[0],(olon,olat)):
        pts=pts[::-1]
    best=(1e10,-1.0)
    for (a,b),(c,d) in zip(pts,pts[1:]):
        dx=(c-a)*lonfac;dy=(d-b)*latfac
        den=dx*dx+dy*dy
        if den<1e-7:continue
        px=(x-a)*lonfac;py=(y-b)*latfac
        t=max(0,min(1,(px*dx+py*dy)/den))
        dist=math.hypot(px-t*dx,py-t*dy)
        cs=(dx*vx+dy*vy)/(math.sqrt(den)*vnorm)
        if dist<best[0]:best=(dist,cs)
    return best


def match_one(qdb,road_db,route_point,bearing):
    x,y=route_point
    dx=MATCH_RADIUS_M/(111320*max(0.2,math.cos(math.radians(y))))
    dy=MATCH_RADIUS_M/110540
    sql='''SELECT e.edge_order,e.geometry_wkt,u.lon,u.lat,v.lon,v.lat FROM edge_box r
         JOIN road.edges e ON e.edge_order=r.edge_order
         JOIN road.nodes u ON u.node_id=e.from_node JOIN road.nodes v ON v.node_id=e.to_node
         WHERE r.minlon<=? AND r.maxlon>=? AND r.minlat<=? AND r.maxlat>=?'''
    candidates=[]
    for eo,wkt,x1,y1,x2,y2 in qdb.execute(sql,(x+dx,x-dx,y+dy,y-dy)):
        pts=parse_wkt(wkt) or [(x1,y1),(x2,y2)]
        d,c=nearest_on_line(route_point,pts,x1,y1,bearing)
        if d<=MATCH_RADIUS_M and c>=MIN_DIRECTION_COS:
            candidates.append((d+6*(1-c),d,int(eo)))
    candidates.sort()
    if not candidates:return None
    # 平行同向道路距离和角度无法区分时放弃，避免错误落到旁侧道路。
    if len(candidates)>1 and candidates[1][0]-candidates[0][0]<1.5:return None
    return candidates[0][2]


def load_route_module():
    files=[Path(AMAP_ROUTE_PY)] if AMAP_ROUTE_PY else list((BASE/'dem_poi').rglob('amap_route.py'))
    if len(files)!=1:raise FileNotFoundError(f'需要唯一amap_route.py，找到{len(files)}份；请设置 AMAP_ROUTE_PY')
    spec=importlib.util.spec_from_file_location('a1_amap_route',str(files[0]))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    print('调用既有路线封装：',files[0])
    return m


def route_hits(paths,idx,db):
    hits=[];matched=0;points=0
    for path in paths:
        for step in path.get('steps',[]):
            sp=step.get('speed_kmh')
            try:sp=float(sp)
            except (ValueError,TypeError):continue
            if not 0<sp<=130:continue
            poly=[]
            for token in (step.get('polyline') or '').split(';'):
                try:
                    a,b=map(float,token.split(','));poly.append(gcj_to_wgs(a,b))
                except (ValueError,TypeError):pass
            if len(poly)<2:continue
            for i,p in enumerate(poly):
                prv=poly[max(0,i-1)];nxt=poly[min(len(poly)-1,i+1)]
                lonfac=111320*math.cos(math.radians(p[1]))
                vector=((nxt[0]-prv[0])*lonfac,(nxt[1]-prv[1])*110540)
                points+=1
                eo=match_one(idx,db,p,vector)
                if eo is not None:
                    hits.append((eo,round(sp,3),step.get('traffic_status') or ''));matched+=1
    return hits,points,matched


def traffic_slot(t):
    h = t.hour
    return ('morning' if 7<=h<10 else 'noon' if 10<=h<17 else
            'evening' if 17<=h<20 else 'evening_late' if 20<=h<22 else 'night')


def previous_success_od_pairs(region, current_meta):
    """仅跳过同日、同时间段、同一份路网的已成功OD；保留跨时段重复观测。"""
    if not SKIP_PREVIOUS_ROUNDS_SAME_SLOT:
        return set()
    started = datetime.now(ZoneInfo('Asia/Shanghai'))
    this_date, this_slot = started.date(), traffic_slot(started)
    out=set()
    for other_run in ROOT.parent.iterdir():
        if not other_run.is_dir() or other_run == ROOT: continue
        of=other_run/region
        op=of/'od_plan.csv'; ol=of/'od_progress.csv'; om=of/'round_meta.json'
        if not (op.is_file() and ol.is_file() and om.is_file()): continue
        try:
            info=json.loads(om.read_text(encoding='utf-8'))
            st=datetime.fromisoformat(info['collection_started_at_china'])
            if st.date()!=this_date or traffic_slot(st)!=this_slot: continue
            if info.get('source_sqlite_sha256')!=current_meta['source_sqlite_sha256']: continue
            with op.open(encoding='utf-8-sig',newline='') as f:
                planned={r['od_id']:(r['origin_gcj'],r['destination_gcj']) for r in csv.DictReader(f)}
            with ol.open(encoding='utf-8-sig',newline='') as f:
                for r in csv.DictReader(f):
                    if r['status']=='ok' and r['od_id'] in planned:
                        out.add(planned[r['od_id']])
        except (OSError,ValueError,KeyError,json.JSONDecodeError):
            # 旧批次日志不完整时不依据猜测跳过，保证不破坏当前结果。
            continue
    return out


def finalize_hits(folder,region,round_start, old_covered):
    """每条边汇总至兼容9列CSV；taken_at取该边实际查询时间中位时刻。"""
    inp=folder/'point_hits.csv'
    if not inp.exists(): return dict(total_edges=0, qualified_edges=0, truly_new_qualified_edges=0,
                                     repeated_old_qualified_edges=0)
    observed={}
    progress=folder/'od_progress.csv'
    with progress.open('r',encoding='utf-8-sig',newline='') as f:
        for row in csv.DictReader(f):
            if row['status']=='ok':
                try: observed[row['od_id']]=datetime.fromisoformat(row['taken_at'])
                except (ValueError,KeyError): pass
    groups=defaultdict(list)
    with inp.open('r',encoding='utf-8-sig',newline='') as f:
        for r in csv.DictReader(f):
            try:
                ts=observed.get(r['od_id'])
                if ts is not None:
                    groups[int(r['edge_order'])].append((float(r['speed_kmh']),r['traffic_status'],ts))
            except (ValueError,TypeError,KeyError): pass
    out=folder/f'{region}_timeslot_edge_speed_INCREMENT.csv'
    qualified=set(); rounds=set()
    with out.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['edge_order','slot_label','taken_at','speed_kmh','speed_p90_kmh',
                                   'sample_pts','traffic_status','source','round_tag'])
        for eo,arr in sorted(groups.items()):
            speeds=[s for s,_,_ in arr]
            status=Counter(st for _,st,_ in arr if st).most_common(1)
            timestamps=sorted(ts for _,_,ts in arr)
            ts=timestamps[len(timestamps)//2]  # 该边命中时刻的中位数，不伪装成单次采样时间
            label=traffic_slot(ts); rounds.add(label)
            if len(arr)>=SAMPLE_PTS_QUALITY: qualified.add(eo)
            w.writerow((eo,label,ts.isoformat(timespec='seconds'),round(statistics.median(speeds),2),
                        round(statistics.mean(speeds),2),len(arr),status[0][0] if status else '',
                        'grid',RUN_ID))
    new = qualified - old_covered
    print(f'[{region}] 速度候选 {len(groups):,}边；达到{SAMPLE_PTS_QUALITY}点门槛 {len(qualified):,}边；'
          f'真正新增合格边 {len(new):,}，已覆盖重复合格边 {len(qualified & old_covered):,}',flush=True)
    print(f'[{region}] 输出：{out}',flush=True)
    return dict(total_edges=len(groups),qualified_edges=len(qualified),
                truly_new_qualified_edges=len(new),
                repeated_old_qualified_edges=len(qualified & old_covered),
                slots_in_output=sorted(rounds))


def collect_region(region,dbpath,folder,od,covered,amap,key):
    meta_path=folder/'round_meta.json'
    meta=json.loads(meta_path.read_text(encoding='utf-8'))
    now=datetime.now(ZoneInfo('Asia/Shanghai'))
    if traffic_slot(now)!=TARGET_SLOT:
        raise RuntimeError(f'当前北京时间{now.isoformat(timespec="seconds")}属于{traffic_slot(now)}，本OD方案只允许{TARGET_SLOT}时段真实试采')
    if 'collection_started_at_china' not in meta:
        meta['collection_started_at_china']=now.isoformat(timespec='seconds')
        meta_path.write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
    else:
        prev=datetime.fromisoformat(meta['collection_started_at_china'])
        if prev.date()!=now.date() or traffic_slot(prev)!=traffic_slot(now):
            raise ValueError('同一RUN_ID不能跨日期或时段混用。请更换RUN_ID，避免速度时间戳错位。')

    indexpath=folder/'edge_rtree_cache.sqlite'
    idx=build_index(dbpath,indexpath,meta['source_sqlite_sha256'])
    idx.execute('ATTACH DATABASE ? AS road',(dbpath.as_uri()+'?mode=ro',))
    hits_file=folder/'point_hits.csv';log_file=folder/'od_progress.csv'
    attempted=set();prior_request_count=0
    if log_file.exists():
        with log_file.open(encoding='utf-8-sig',newline='') as f:
            for row in csv.DictReader(f):
                if row.get('status')=='request_started':
                    attempted.add(row['od_id']);prior_request_count+=1
                elif row.get('status') in ('ok','transport_error','api_failed'):
                    attempted.add(row['od_id'])
    if prior_request_count:
        print(f'[{region}] 本RUN_ID累计发起请求{prior_request_count}次，计入总上限；已尝试的OD不自动重采',flush=True)
    previous=previous_success_od_pairs(region,meta)
    print(f'[{region}] 同一时段历史成功OD（跳过重复查询）: {len(previous)}',flush=True)
    success=0;failed=0;skipped_old=0;stop_reason='od_exhausted'
    begin=time.monotonic();deadline=begin+COLLECT_MINUTES_PER_REGION*60
    print(f'[{region}] 开始限时采集，最多{COLLECT_MINUTES_PER_REGION:g}分钟 / {MAX_REQUESTS_PER_REGION}次请求',flush=True)
    try:
        with hits_file.open('a',encoding='utf-8-sig',newline='') as hf, log_file.open('a',encoding='utf-8-sig',newline='') as lf:
            hw=csv.writer(hf);lw=csv.writer(lf)
            if hits_file.stat().st_size==0:hw.writerow(['od_id','edge_order','speed_kmh','traffic_status'])
            if log_file.stat().st_size==0:lw.writerow(['od_id','taken_at','status','hit_count','infocode'])
            for item in od:
                if item['od_id'] in attempted: continue
                if (item['origin_gcj'],item['destination_gcj']) in previous:
                    skipped_old+=1;continue
                if prior_request_count+success+failed>=MAX_REQUESTS_PER_REGION:
                    stop_reason='request_cap';break
                if time.monotonic()+API_REQUEST_TIMEOUT_MARGIN_S>=deadline:
                    stop_reason='time_budget';break
                tm=datetime.now(ZoneInfo('Asia/Shanghai'))
                if traffic_slot(tm)!=traffic_slot(datetime.fromisoformat(meta['collection_started_at_china'])):
                    stop_reason='slot_boundary';break
                tm_str=tm.isoformat(timespec='seconds')
                # 请求前持久化，避免进程中断导致重复扣费或突破50次累计上限。
                lw.writerow((item['od_id'],tm_str,'request_started',0,''));lf.flush()
                try:
                    data=amap.fetch_route(key,item['origin_gcj'],item['destination_gcj'],
                                          strategy_name=ROUTE_STRATEGY,api=API_VERSION)
                except KeyboardInterrupt:
                    stop_reason='user_interrupted'
                    print(f'[{region}] 用户中断，现有请求日志已保留',flush=True)
                    break
                except Exception as exc:
                    failed+=1;lw.writerow((item['od_id'],tm_str,'transport_error',0,type(exc).__name__));lf.flush()
                    print(f'[{region}] {item["od_id"]}: 传输失败 {type(exc).__name__}',flush=True)
                    time.sleep(SECONDS_BETWEEN_CALLS);continue
                if data.get('status')!='1':
                    code=str(data.get('infocode') or 'unknown')
                    failed+=1;lw.writerow((item['od_id'],tm_str,'api_failed',0,code));lf.flush()
                    print(f'[{region}] {item["od_id"]}: 高德返回失败 infocode={code}',flush=True)
                    if code.startswith('100') or code.startswith('200'):
                        stop_reason='api_limit_or_auth';break
                    time.sleep(SECONDS_BETWEEN_CALLS);continue
                edgehits,npts,nmatched=route_hits(data.get('paths',[]),idx,dbpath)
                for eo,sp,st in edgehits: hw.writerow((item['od_id'],eo,sp,st))
                hf.flush();lw.writerow((item['od_id'],tm_str,'ok',len(edgehits),''));lf.flush()
                success+=1
                if success==1 or (success+failed)%PRINT_EVERY_N_REQUESTS==0:
                    print(f'[{region}] 本次成功{success} / 失败{failed} / 本批跳过既往{skipped_old}；'
                          f'最新{item["od_id"]} 路径点{npts}、落边点{nmatched}，'
                          f'运行{(time.monotonic()-begin)/60:.1f}分钟',flush=True)
                time.sleep(SECONDS_BETWEEN_CALLS)
    finally:
        idx.close()
    stats=finalize_hits(folder,region,meta['collection_started_at_china'],covered)
    elapsed=round((time.monotonic()-begin)/60,2)
    validation=dict(region=region,result='COLLECTED_NOT_FULL_COVERAGE',
        request_success_this_run=success,request_failed_this_run=failed,
        previous_successful_od_skipped=skipped_old,run_minutes=elapsed,stop_reason=stop_reason,
        old_qualified_edge_count=len(covered),
        # 兼容旧报告字段，但这里的new明确修正为真正新增，不再把重复覆盖算进去。
        new_qualified_edge_count=stats['truly_new_qualified_edges'],
        qualified_edges_in_increment=stats['qualified_edges'],
        repeated_old_qualified_edges=stats['repeated_old_qualified_edges'],
        edges_in_increment=stats['total_edges'],speed_slots_in_increment=stats['slots_in_output'],
        source_sqlite_sha256=meta['source_sqlite_sha256'],
        caveats=['导航预计耗时推算，不是车载GPS实测','样本点数是路径折线匹配点数，不是独立车辆数',
                 '相同时间段的历史OD只跳过本日同路网同一时段已查询者',
                 '同一条边的速度是本轮多次路线点的中位数，taken_at为命中时间中位数',
                 '数据不得超出许可用途再分发'])
    (folder/'collection_validation.json').write_text(json.dumps(validation,ensure_ascii=False,indent=2),encoding='utf-8')
    print(f'[{region}] 结束：成功{success}次、失败{failed}次、耗时{elapsed}分钟，原因={stop_reason}',flush=True)
    return validation


def evaluate_pilot(folder,od,region):
    hitfile=folder/'point_hits.csv'
    log=folder/'od_progress.csv'
    speedfile=folder/f'{region}_timeslot_edge_speed_INCREMENT.csv'
    if not (hitfile.exists() and log.exists() and speedfile.exists()):return
    target_by_id={r['od_id']:int(r['target_edge_order']) for r in od}
    counts=Counter()
    with hitfile.open('r',encoding='utf-8-sig',newline='') as f:
        for r in csv.DictReader(f):
            try:
                key=(r['od_id'],int(r['edge_order']))
                counts[key]+=1
            except (KeyError,ValueError):pass
    statuses={}
    with log.open('r',encoding='utf-8-sig',newline='') as f:
        for r in csv.DictReader(f):
            if r['od_id'] in target_by_id:statuses[r['od_id']]=r['status']
    report_rows=[]
    for item in od:
        oid=item['od_id'];target=int(item['target_edge_order'])
        hit=counts.get((oid,target),0)
        report_rows.append({'od_id':oid,'status':statuses.get(oid,'not_requested'),
                            'target_edge_order':target,'target_match_points':hit,
                            'target_hit_at_least_once':int(hit>0),'target_qualified_in_one_od':int(hit>=SAMPLE_PTS_QUALITY)})
    with (folder/'pilot_od_target_hits.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(report_rows[0]));w.writeheader();w.writerows(report_rows)
    orig=find_speed(region)
    old_all,old_slot,_=historical_coverage(region,orig)
    new_all=set();new_slot=set()
    _qualified_csv(speedfile,region,new_all,new_slot)
    ok=[r for r in report_rows if r['status']=='ok']
    qualified_od=[r for r in ok if r['target_qualified_in_one_od']]
    hit_od=[r for r in ok if r['target_hit_at_least_once']]
    summary={'strategy':'长走廊补缺','slot':TARGET_SLOT,'candidate_ods':len(od),
             'requested_ods':sum(r['status']!='not_requested' for r in report_rows),
             'successful_ods':len(ok),'target_hit_at_least_once_ods':len(hit_od),
             'target_5_match_points_in_one_od':len(qualified_od),
             'target_hit_rate_successful_ods':round(len(hit_od)/len(ok),4) if ok else None,
             'target_5pt_rate_successful_ods':round(len(qualified_od)/len(ok),4) if ok else None,
             'qualified_edges_increment_all':len(new_all),
             'truly_new_qualified_edges_all':len(new_all-old_all),
             'truly_new_qualified_edges_noon':len(new_slot-old_slot),
             'note':'目标边统计来自实际匹配点；资格定义为单次OD内点数>=5。新增边按历史原始+四轮比较，非离线A*预测。'}
    (folder/'pilot_quality_report.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(f'[{region}] 试采质检结果：{summary}',flush=True)


print('数据目录：',BASE,'\n采集批次：',ROOT,'\n模式：',MODE)
if MODE not in ('preview','collect'):raise ValueError('MODE只能是preview或collect')
if REGIONS!=('shenzhen',):raise ValueError('此脚本只允许深圳试采')
if TARGET_SLOT!='noon':raise ValueError('此候选文件针对noon时段，不能随意修改TARGET_SLOT')
if MODE=='collect':
    if not CONFIRM_DERIVED_DATA_RIGHTS:
        raise PermissionError('需要先确认相关路线及交通数据可保存/衍生使用，再设置CONFIRM_DERIVED_DATA_RIGHTS=True')
    now=datetime.now(ZoneInfo('Asia/Shanghai'))
    if traffic_slot(now)!=TARGET_SLOT:
        raise RuntimeError(f'当前北京时间{now.isoformat(timespec="seconds")}非noon，不可采集；零API请求。')
prepared=[]
for region in REGIONS:
    dbpath=BASE/'sqlite_new_version'/f'{region}.sqlite'
    if not dbpath.is_file():raise FileNotFoundError(dbpath)
    speedfile=find_speed(region)
    folder=ROOT/region;folder.mkdir(parents=True,exist_ok=True)
    od,covered=plan_region(region,dbpath,speedfile,folder)
    prepared.append((region,dbpath,folder,od,covered))
if MODE=='collect':
    amap=load_route_module()
    key=getpass.getpass('输入Web服务Key（不保存、不打印）：').strip()
    if not key:raise ValueError('Web服务Key不能为空')
    for region,dbpath,folder,od,covered in prepared:
        result=collect_region(region,dbpath,folder,od,covered,amap,key)
        evaluate_pilot(folder,od,region)
else:
    for region,dbpath,folder,od,covered in prepared:
        print(f'[{region}] 完成50组候选导入及历史核对，零API：{folder/"od_plan.csv"}')
print('结束。仅写入独立批次文件，原SQLite与历史速度CSV未修改。')