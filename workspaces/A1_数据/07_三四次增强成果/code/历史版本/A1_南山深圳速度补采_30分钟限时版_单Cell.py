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
MODE = 'collect'                 # collect=真实查询；preview=仅生成OD计划、完全不调用API
REGIONS = ('nanshan', 'shenzhen') # 可只填 ('nanshan',)
RUN_ID = 'speed_round_02'        # 新批次，避免污染前20次试采；新日期或新时段请换RUN_ID
OD_PER_REGION = 700             # 为15分钟连续查询准备足够OD（不等于实际请求量）
MAX_REQUESTS_PER_REGION = 300    # 每区域请求硬上限；时间、额度、OD也可能提前终止
COLLECT_MINUTES_PER_REGION = 15.0  # 南山15分钟，深圳15分钟；另加索引构建时间，总计约30分钟
API_REQUEST_TIMEOUT_MARGIN_S = 35  # 距截止不足35秒就不再发起请求（API本身超时30秒）
SKIP_PREVIOUS_ROUNDS_SAME_SLOT = True  # 同日期同一时段跳过上一轮成功查询的相同OD
PRINT_EVERY_N_REQUESTS = 10       # 每10次汇报一次，防止Notebook输出被截断
API_VERSION = 'v5'
ROUTE_STRATEGY = 'fastest'       # 延续组员 amap_route.py 的策略名；先不混入旧的策略码
SECONDS_BETWEEN_CALLS = 1.2     # 单线程请求间隔；实际调用还需遵守账户额度
MATCH_RADIUS_M = 35.0
MIN_DIRECTION_COS = 0.2
SAMPLE_PTS_QUALITY = 5
CONFIRM_DERIVED_DATA_RIGHTS = False  # 获得相关路由/交通数据保存及衍生使用许可后才可设为True
# 可填写目录（不是某个文件），None表示自动寻找旧速度CSV和原路线封装文件
SPEED_CSV_DIR = None
AMAP_ROUTE_PY = None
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
    folder=Path(SPEED_CSV_DIR) if SPEED_CSV_DIR else BASE
    matches=sorted(folder.rglob(f'{region}_timeslot_edge_speed.csv'))
    if len(matches)!=1:
        raise FileNotFoundError(f'{region}旧速度CSV应恰好找到1份，当前{len(matches)}份：{matches[:8]}。请设置SPEED_CSV_DIR')
    return matches[0]


def coverage(csvpath):
    seen=set(); count=0
    with csvpath.open('r',encoding='utf-8-sig',newline='') as f:
        r=csv.DictReader(f)
        if not {'edge_order','sample_pts'}.issubset(set(r.fieldnames or [])):
            raise ValueError(f'CSV缺少edge_order或sample_pts: {csvpath}')
        for row in r:
            count+=1
            try:
                if int(row['sample_pts'])>=SAMPLE_PTS_QUALITY:seen.add(int(row['edge_order']))
            except (TypeError,ValueError): pass
    return seen,count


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


def plan_region(region, dbpath, speedfile, folder):
    plan=folder/'od_plan.csv'
    source_sha=sha(dbpath); meta=folder/'round_meta.json'
    if meta.exists():
        prev=json.loads(meta.read_text(encoding='utf-8'))
        if prev.get('source_sqlite_sha256')!=source_sha:
            raise ValueError(f'{region}路网已变化，禁止复用旧的OD与边编号：{folder}')
    covered,oldrows=coverage(speedfile)
    if plan.exists():
        with plan.open(encoding='utf-8-sig',newline='') as f: od=list(csv.DictReader(f))
        print(f'[{region}] 复用已有OD {len(od)}组，旧有效边{len(covered):,}')
        return od,covered
    rng=random.Random(20261125+(0 if region=='nanshan' else 1));pool=[];max_pool=8000
    con=sqlite3.connect(f'{dbpath.as_uri()}?mode=ro',uri=True)
    try:
        query='''SELECT e.edge_order,e.from_node,e.to_node,e.highway,
                 n1.lon,n1.lat,n2.lon,n2.lat
                 FROM edges e JOIN nodes n1 ON e.from_node=n1.node_id
                 JOIN nodes n2 ON e.to_node=n2.node_id'''
        total=con.execute('SELECT COUNT(*) FROM edges').fetchone()[0]
        for row in con.execute(query):
            eo,a,b,hw,x1,y1,x2,y2=row
            if eo in covered:continue
            if not (104<=x1<=118 and 18<=y1<=27 and 104<=x2<=118 and 18<=y2<=27):continue
            if geo_dist_m((x1,y1),(x2,y2))<12:continue
            weight=road_priority(hw)
            k=rng.random()**(1.0/weight)
            item=(k,(int(eo),float(x1),float(y1),float(x2),float(y2),str(hw)))
            if len(pool)<max_pool:heapq.heappush(pool,item)
            elif k>pool[0][0]:heapq.heapreplace(pool,item)
        candidates=[v for _,v in pool]
    finally:con.close()
    if len(candidates)<2:raise RuntimeError(f'{region}未覆盖候选道路不足，请核对输入速度CSV')
    lo,hi=(800,6000) if region=='nanshan' else (1500,11000)
    od=[];used=set();trials=0
    while len(od)<OD_PER_REGION and trials<OD_PER_REGION*200:
        trials+=1
        p,q=rng.sample(candidates,2)
        origin=(p[1],p[2]);dest=(q[3],q[4]);dist=geo_dist_m(origin,dest)
        if not lo<=dist<=hi:continue
        key=(round(origin[0],4),round(origin[1],4),round(dest[0],4),round(dest[1],4))
        if key in used:continue
        used.add(key)
        go=wgs_to_gcj(*origin);gd=wgs_to_gcj(*dest)
        od.append(dict(od_id=f'{region}_{len(od)+1:04d}',origin_gcj=f'{go[0]:.6f},{go[1]:.6f}',
                       destination_gcj=f'{gd[0]:.6f},{gd[1]:.6f}',target_edge_order=p[0],
                       partner_edge_order=q[0],approx_distance_m=round(dist)))
    if len(od)<OD_PER_REGION//2:raise RuntimeError('无法生成足够OD，请检查地理范围和距离阈值')
    with plan.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(od[0]));w.writeheader();w.writerows(od)
    meta.write_text(json.dumps(dict(region=region,source_sqlite_sha256=source_sha,
        source_speed_csv=str(speedfile),source_speed_sha256=sha(speedfile),
        source_speed_rows=oldrows,covered_edges_before=len(covered),edges_total=total,
        initial_time_china=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds'),
        distance_method='approximate local metric; OD points are graph nodes; coverage not guaranteed'),
        ensure_ascii=False,indent=2),encoding='utf-8')
    print(f'[{region}] 旧记录{oldrows:,}，合格覆盖边{len(covered):,}/{total:,}，生成候选OD {len(od)}组')
    return od,covered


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
    completed=set()
    if log_file.exists():
        with log_file.open(encoding='utf-8-sig',newline='') as f:
            for row in csv.DictReader(f):
                if row['status']=='ok':completed.add(row['od_id'])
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
                if item['od_id'] in completed: continue
                if (item['origin_gcj'],item['destination_gcj']) in previous:
                    skipped_old+=1;continue
                if success+failed>=MAX_REQUESTS_PER_REGION:
                    stop_reason='request_cap';break
                if time.monotonic()+API_REQUEST_TIMEOUT_MARGIN_S>=deadline:
                    stop_reason='time_budget';break
                tm=datetime.now(ZoneInfo('Asia/Shanghai'))
                if traffic_slot(tm)!=traffic_slot(datetime.fromisoformat(meta['collection_started_at_china'])):
                    stop_reason='slot_boundary';break
                tm_str=tm.isoformat(timespec='seconds')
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


print('数据目录：',BASE,'\n采集批次：',ROOT,'\n模式：',MODE)
if MODE not in ('preview','collect'):raise ValueError('MODE只能是preview或collect')
if MODE=='collect':
    if not CONFIRM_DERIVED_DATA_RIGHTS:
        raise PermissionError('须先确认获得路线及交通内容的存储/衍生使用授权，再设置CONFIRM_DERIVED_DATA_RIGHTS=True')
    amap=load_route_module()
    key=getpass.getpass('输入Web服务Key（不保存、不打印）：').strip()
    if not key:raise ValueError('Web服务Key不能为空')
for region in REGIONS:
    dbpath=BASE/'sqlite_new_version'/f'{region}.sqlite'
    if not dbpath.is_file():raise FileNotFoundError(dbpath)
    speedfile=find_speed(region)
    folder=ROOT/region;folder.mkdir(parents=True,exist_ok=True)
    od,covered=plan_region(region,dbpath,speedfile,folder)
    if MODE=='collect':
        region_result=collect_region(region,dbpath,folder,od,covered,amap,key)
        if region_result['stop_reason']=='api_limit_or_auth':
            print('高德返回额度或鉴权错误，停止所有区域，避免继续请求。',flush=True)
            break
    else:print(f'[{region}] 仅完成离线OD规划：{folder/"od_plan.csv"}')
print('运行结束。已写入独立批次CSV/JSON；原SQLite及历史速度CSV均未修改。')