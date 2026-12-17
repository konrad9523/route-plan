#[AI]
# 深圳第九轮：按道路等级与交通时段双重缺口动态规划OD，最多180分钟受控API补采。
# 每次路线取实际请求时段；跨时段仍自动继续，但不混合不同时段的匹配点；九列增量按(edge_order, slot_label)输出。
# 原始速度+前八轮全部纳入覆盖率及OD历史去重；Key仅在启动输入一次，之后自动诊断、分时段规划、采集与验收。
# 核心：只读原SQLite与旧速度CSV；独立保存增量；不保存API Key、不覆盖旧CSV、不更新SQLite。
# 依赖：Python 3.10+标准库；复用上游 amap_route.py 的 v5/v3 请求和step归一化。
from __future__ import annotations
import csv, getpass, hashlib, heapq, importlib.util, json, math, random, sqlite3, statistics, time
from collections import defaultdict, Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# ========================= 手动配置 =========================
MODE = 'collect'  # 启动时一次性确认许可并输入Key；随后离线规划、自动采集
REGIONS = ('shenzhen',)
RUN_ID = 'speed_round_09_grade_slot_adaptive_180min'  # 第九轮独立批次，绝不覆写既有速度数据
TARGET_SLOT = None  # 启动后自动识别；有旧计划时使用计划记录的初始目标时段
COLLECT_HOURS_TOTAL = 3.0  # 180分钟；从正式请求开始计时（不含前面的诊断和离线规划）
MAX_TOTAL_API_REQUESTS = 1300  # 3小时累计最多1300次；8秒最小间隔，先到先停
MIN_SECONDS_BETWEEN_REQUEST_STARTS = 8.0  # 限速；真正间隔可能更大
REQUEST_TIMEOUT_MARGIN_S = 35.0
MAX_CONSECUTIVE_FAILURES = 8
PRINT_EVERY_N_REQUESTS = 20
API_VERSION = 'v5'
ROUTE_STRATEGY = 'fastest'
MATCH_RADIUS_M = 35.0
MIN_DIRECTION_COS = 0.2
SAMPLE_PTS_QUALITY = 5
CONFIRM_DERIVED_DATA_RIGHTS = False  # 确认有许可后改True；程序启动时只询问一次YES和Key
PLAN_OD_COUNT = 1755      # 多时段候选总量由各时段请求预算动态分配
PLAN_MIN_TARGET_LENGTH_M = 130.0
PLAN_PREFER_GE5_VERTICES = True
PLAN_MAX_ORIGINS_PER_2KM_GRID = 12
PLAN_MIN_NOVEL_SLOT_EDGES = 3
PLAN_MAX_ASTAR_VISITS = 35000
PLAN_MAX_TRIALS = 260000
OD_NEAR_DUP_RADIUS_M = 150.0
OD_INPUT_PATH = None    # 本版程序自行生成新候选，不读取旧50条
SPEED_CSV_DIR = None
AMAP_ROUTE_PY = None
EXPECTED_SQLITE_SHA256 = 'd9b9a750ae3c3a275f531047f063cea6b6639d2c3dfa28f075479287d3177777'
HISTORY_ROUNDS = ('speed_round_01','speed_round_02','speed_round_03','speed_round_04',
                  'speed_round_05_long_corridor_pilot_noon','speed_round_06_long_corridor_2h_noon',
                  'speed_round_07_auto_80min','speed_round_08_grade_targeted_150min_auto')
SKIP_PREVIOUS_ROUNDS_SAME_SLOT = True  # 基于请求时刻标识真实时段，检查历史成功OD的近似重复
NEAR_DUP_RADIUS_M = OD_NEAR_DUP_RADIUS_M
PLAN_FIELDS = ['od_id','origin_gcj','destination_gcj','target_edge_order','partner_edge_order','approx_distance_m','planning_slot']
# ========================= 手动配置结束 =========================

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


def _qualified_csv(csvpath, region, all_covered, slot_covered, per_slot=None):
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
                    label=(row.get('slot_label') or '').strip()
                    if per_slot is not None:per_slot[label].add(eo)
                    if label==TARGET_SLOT:slot_covered.add(eo)
            except (ValueError,TypeError):pass
    return count


def historical_coverage(region, original_csv):
    all_covered=set();slot_covered=set();by_slot=defaultdict(set);sources=[]
    n=_qualified_csv(original_csv,region,all_covered,slot_covered,by_slot)
    sources.append({'path':str(original_csv),'sha256':sha(original_csv),'rows':n})
    for rid in HISTORY_ROUNDS:
        p=BASE/'dem_poi'/'07_增量时段速度采集'/rid/region/f'{region}_timeslot_edge_speed_INCREMENT.csv'
        if not p.is_file():raise FileNotFoundError(f'不能漏读历史批次: {p}')
        n=_qualified_csv(p,region,all_covered,slot_covered,by_slot)
        sources.append({'path':str(p),'sha256':sha(p),'rows':n})
    return all_covered,slot_covered,by_slot,sources


# ------------------ 路网等级覆盖检测（独立于是否调用 API） ------------------
SLOT_LIST = ('morning','noon','evening','evening_late','night')
ROAD_CLASSES = ('motorway','trunk','primary','secondary','tertiary')
MOTOR_TYPES = {'motorway','motorway_link','trunk','trunk_link','primary','primary_link',
               'secondary','secondary_link','tertiary','tertiary_link',
               'residential','unclassified','service','living_street'}
# 第九轮降低已较充分的高速/快速主干权重，提高三级、次干和主干路权重。
CLASS_IMPORTANCE = {'motorway':0.60,'trunk':0.75,'primary':1.35,
                    'secondary':1.75,'tertiary':1.55}

def normalize_highway(raw):
    """保留 OSM 常见复合字段，用实际 highway 而不是 OD 目标边猜测道路等级。"""
    import ast
    s=str(raw or '').strip().lower()
    if not s:return 'unknown'
    if s.startswith('['):
        try:
            arr=ast.literal_eval(s)
            if isinstance(arr,(list,tuple,set)):
                parts=[str(x).strip().lower() for x in arr]
                for h in parts:
                    if h in MOTOR_TYPES:return h
        except (SyntaxError,ValueError,TypeError):pass
    parts=s.replace('|',';').replace(',',';').replace('"','').replace("'",'').split(';')
    for x in parts:
        h=x.strip()
        if h in MOTOR_TYPES:return h
    return s if len(s)<80 else s[:77]+'...'

def major_class(h):
    h=normalize_highway(h)
    return next((c for c in ROAD_CLASSES if h==c or h==c+'_link'),None)

def read_edge_types(dbpath):
    con=sqlite3.connect(f'{dbpath.as_uri()}?mode=ro',uri=True)
    try:
        columns={r[1] for r in con.execute('PRAGMA table_info(edges)')}
        if not {'edge_order','highway'}.issubset(columns):
            raise ValueError('源 SQLite 缺少 edges.edge_order/highway，无法按道路等级检测')
        out={};dup=0
        for eo,highway in con.execute('SELECT edge_order,highway FROM edges'):
            if eo is None:continue
            eo=int(eo)
            if eo in out:dup+=1
            out[eo]=normalize_highway(highway)
        if dup:raise ValueError(f'路网有重复 edge_order: {dup}')
        return out
    finally:con.close()

def export_table_csv(path,rows):
    if not rows:return
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)

def road_grade_diagnosis(folder,edge_types,covered_all,covered_by_slot,phase='采前',planning_slot=None):
    """本地精确诊断：分母为实际 SQLite edges；分子为真实合格记录的 edge_order 并集。"""
    by_h=defaultdict(set);by_c=defaultdict(set)
    for eo,h in edge_types.items():
        by_h[h].add(eo)
        c=major_class(h)
        if c:by_c[c].add(eo)
    groups={'全路网(全部edges)':set(edge_types),
            '常规机动车道路(白名单)':{eo for eo,h in edge_types.items() if h in MOTOR_TYPES},
            '主要通行道路(高速至次干含link)':set().union(*(by_c[c] for c in ROAD_CLASSES[:4])),
            '主要通行道路(高速至三级含link)':set().union(*(by_c[c] for c in ROAD_CLASSES))}
    for c in ROAD_CLASSES:groups['等级组:'+c+'(含link)']=by_c[c]
    for h in sorted(by_h):groups['highway='+h]=by_h[h]
    rows=[]
    for name,group in groups.items():
        for slot in ('all',*SLOT_LIST):
            source=covered_all if slot=='all' else covered_by_slot.get(slot,set())
            good=len(group & source)
            rows.append({'统计口径':name,'时段':slot,'道路总数':len(group),
                         '合格有向边数':good,'覆盖率%':round(100*good/len(group),2) if group else None,
                         '未合格边数':len(group)-good})
    export_table_csv(folder/f'道路等级覆盖率_{phase}.csv',rows)
    indexed={(r['统计口径'],r['时段']):r for r in rows}
    print(f'[{phase}道路等级诊断] 路网总边数 {len(edge_types):,}；合格要求每条边单批次sample_pts>=5且0<speed<=130',flush=True)
    for c in ROAD_CLASSES:
        allrow=indexed[('等级组:'+c+'(含link)','all')]
        slotrow=indexed[('等级组:'+c+'(含link)',planning_slot or 'noon')]
        print(f'  {c:10s}: 全时段 {allrow["合格有向边数"]:,}/{allrow["道路总数"]:,} '
              f'({allrow["覆盖率%"]}%)，{planning_slot or "noon"} {slotrow["合格有向边数"]:,} '
              f'({slotrow["覆盖率%"]}%)',flush=True)
    unknown={k:len(v & set(edge_types)) for k,v in covered_by_slot.items() if k not in SLOT_LIST}
    if unknown:
        print('[历史时段标签提示] 未识别标签各自的合格道路：',unknown,
              '；这些只计入all，不擅自映射到morning',flush=True)
    summary={'phase':phase,'source_sqlite_sha256':EXPECTED_SQLITE_SHA256,
             'planning_slot':planning_slot,'road_count':len(edge_types),
             'qualified_all':len(covered_all & set(edge_types)),
             'unrecognized_slot_counts':unknown,
             'focus_before':{c:indexed[('等级组:'+c+'(含link)',planning_slot or 'noon')] for c in ROAD_CLASSES},
             'source':'源SQLite edges及原始速度+完整历史增量的边级合格并集',
             'metric':'每个独立批次记录 sample_pts>=5 且 0<speed_kmh<=130，禁止跨批次拼点'}
    (folder/f'道路等级诊断_{phase}.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    return summary


def plan_grade_weights(edges,covered_slot):
    """基于实测等级缺口，不用主观虚构等级覆盖数据。"""
    bygrade=defaultdict(list)
    for eo,e in edges.items():
        c=e['class']
        if c and eo not in covered_slot and e['length']>=PLAN_MIN_TARGET_LENGTH_M:
            if not PLAN_PREFER_GE5_VERTICES or e['vertices']>=5:bygrade[c].append(eo)
    # 如几何复杂度过滤后备选不足，则调用方可以回退到未覆盖长边池。
    n_by_class=Counter(e['class'] for e in edges.values() if e['class'])
    qualified=Counter(edges[eo]['class'] for eo in covered_slot if eo in edges and edges[eo]['class'])
    weights={}
    for c in ROAD_CLASSES:
        ratio=qualified[c]/n_by_class[c] if n_by_class[c] else 0
        # 等级重要性×可有效规划的缺口量平方根×该等级相对未覆盖率。
        weights[c]=CLASS_IMPORTANCE[c]*(max(1,len(bygrade[c]))**.5)*(0.45+1.35*(1-ratio))
        if not bygrade[c]:weights[c]=0.0
    return bygrade,weights, {c:{'道路总数':n_by_class[c], '当前时段合格边':qualified[c],
                                  '已合格比例':round(qualified[c]/n_by_class[c],4) if n_by_class[c] else None,
                                  '可规划未合格长边且顶点>=5':len(bygrade[c]),
                                  '抽样权重':round(weights[c],3)} for c in ROAD_CLASSES}

def hist_successful_od_pairs(region, only_slot=None):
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
                    if only_slot is not None and traffic_slot(tm)!=only_slot:continue
                    item=plans[r['od_id']]
                    a=tuple(map(float,item['origin_gcj'].split(',')))
                    b=tuple(map(float,item['destination_gcj'].split(',')))
                    out.append((traffic_slot(tm),a,b))
                except (KeyError,TypeError,ValueError):pass
    return out




# --------- 第九轮180分钟：按多个实际时段分别优化OD并自动切换 ---------
def local_meters(p):
    return (p[0]*111320*math.cos(math.radians(22.65)),p[1]*110540)

class NearOD:
    def __init__(self,radius_m):
        self.r=radius_m;self.groups=defaultdict(list);self.exact=set()
    def cell(self,p):
        x,y=local_meters(p);return int(x//self.r),int(y//self.r)
    def add(self,a,b):
        key=(a,b)
        if key in self.exact:return
        self.exact.add(key);self.groups[self.cell(a)].append((a,b))
    def has(self,a,b):
        if (a,b) in self.exact:return True
        x,y=self.cell(a)
        for di in (-1,0,1):
            for dj in (-1,0,1):
                for c,d in self.groups.get((x+di,y+dj),()):
                    if geo_dist_m(a,c)<=self.r and geo_dist_m(b,d)<=self.r:return True
        return False


def point_on_edge(edge,nodes,fraction=.40):
    pts=parse_wkt(edge['wkt']);a=nodes[edge['u']];b=nodes[edge['v']]
    if len(pts)<2:pts=[a,b]
    if geo_dist_m(pts[0],a)>geo_dist_m(pts[-1],a):pts=pts[::-1]
    spans=[geo_dist_m(p,q) for p,q in zip(pts,pts[1:])]
    total=sum(spans)
    if total<1:return None,len(pts)
    rem=total*fraction
    for i,length in enumerate(spans):
        if rem<=length:
            t=rem/max(1e-9,length)
            return (pts[i][0]+t*(pts[i+1][0]-pts[i][0]),pts[i][1]+t*(pts[i+1][1]-pts[i][1])),len(pts)
        rem-=length
    return pts[-1],len(pts)


def local_graph(path):
    con=sqlite3.connect(f'{path.as_uri()}?mode=ro',uri=True)
    try:
        nodes={n:(float(lon),float(lat)) for n,lon,lat in con.execute('SELECT node_id,lon,lat FROM nodes')}
        edges={};adj=defaultdict(list)
        q='SELECT edge_order,from_node,to_node,highway,length_m,speed_kph,geometry_wkt FROM edges'
        for eo,u,v,h,length,speed,wkt in con.execute(q):
            if u not in nodes or v not in nodes:continue
            try:
                length=float(length);eo=int(eo)
                if not 0<length<100000:continue
            except (TypeError,ValueError):continue
            h=normalize_highway(h)
            typ=next((t for t in ('motorway','trunk','primary','secondary','tertiary') if h in (t,t+'_link')),None)
            try: s=float(speed) if speed is not None else 35.
            except (ValueError,TypeError):s=35.
            if not math.isfinite(s) or not 0<s<=130:s=35.
            edges[eo]={'eo':eo,'u':u,'v':v,'class':typ,'length':length,'speed':s,'wkt':wkt or '',
                       'highway':h,'vertices':max(2,(wkt or '').count(',')+1)}
            if h in ('motorway','motorway_link','trunk','trunk_link','primary','primary_link',
                     'secondary','secondary_link','tertiary','tertiary_link','residential','unclassified',
                     'service','living_street'):
                adj[u].append((v,eo,length/max(8,s)))
        return nodes,edges,adj
    finally:con.close()


def path_astar(a,b,nodes,adj):
    if a not in nodes or b not in nodes:return None
    if a==b:return []
    tgt=nodes[b]
    def heuristic(n):return geo_dist_m(nodes[n],tgt)/130
    heap=[(heuristic(a),0,a)];g={a:0};parent={};visited=0
    while heap and visited<PLAN_MAX_ASTAR_VISITS:
        _,cost,u=heapq.heappop(heap)
        if cost>g.get(u,float('inf'))+1e-9:continue
        visited+=1
        if u==b:
            out=[]
            while u!=a:
                pre,eo=parent[u];out.append(eo);u=pre
            out.reverse();return out
        for v,eo,c in adj.get(u,()):
            candidate=cost+c
            if candidate<g.get(v,float('inf')):
                g[v]=candidate;parent[v]=(u,eo)
                heapq.heappush(heap,(candidate+heuristic(v),candidate,v))
    return None


def make_plan(region,dbpath,covered_all,covered_slot):
    import random
    print(f'[离线规划] 按{TARGET_SLOT}时段及道路等级缺口规划新候选；不消耗API额度',flush=True)
    nodes,edges,adj=local_graph(dbpath)
    allowed=['primary','secondary','tertiary','trunk','motorway']
    raw=[eo for eo,e in edges.items() if e['class'] in allowed and eo not in covered_slot
         and e['length']>=PLAN_MIN_TARGET_LENGTH_M]
    # 严格保持历史已合格边在候选集合之外；缺口不足时立即停止，不偷偷降级质量门槛。
    if len(raw)<PLAN_OD_COUNT:raise RuntimeError(f'未覆盖且满足长度门槛的候选目标边只有{len(raw)}条，无法生成{PLAN_OD_COUNT}条')
    good=[eo for eo in raw if edges[eo]['vertices']>=5]
    preferred=good if PLAN_PREFER_GE5_VERTICES and len(good)>=PLAN_OD_COUNT else raw
    grade_pools,grade_weights,grade_stats=plan_grade_weights(edges,covered_slot)
    if len(good)<PLAN_OD_COUNT:
        # 五顶点目标不足以供应预定总量时使用所有长边池，但记录降级而不伪称均满足5顶点。
        grade_pools={c:[eo for eo in preferred if edges[eo]['class']==c] for c in ROAD_CLASSES}
        for c in ROAD_CLASSES:
            grade_weights[c]=grade_weights[c] if grade_pools[c] else 0.0
    active_grades=[c for c in ROAD_CLASSES if grade_pools[c] and grade_weights[c]>0]
    if not active_grades:raise RuntimeError('没有可用于等级补缺的候选长边')
    print('[分级采样] 实测时段缺口自适应权重：',grade_stats,flush=True)
    ends=[eo for eo in raw if edges[eo]['class'] in ('primary','secondary','tertiary','trunk')]
    if not ends:raise RuntimeError('无法找到合适的路网终点')
    print(f'[离线规划] 道路节点{len(nodes):,}、边{len(edges):,}；未覆盖目标边{len(raw):,}、几何顶点>=5的候选{len(good):,}',flush=True)
    old=NearOD(OD_NEAR_DUP_RADIUS_M)
    pairs=hist_successful_od_pairs(region,TARGET_SLOT)
    for _,a,b in pairs:old.add(gcj_to_wgs(*a),gcj_to_wgs(*b))
    new=NearOD(OD_NEAR_DUP_RADIUS_M)
    rng=random.Random(20261127+712+sum(ord(ch) for ch in TARGET_SLOT))
    used_targets=set();grid_count=Counter();planned_slot=set();plan=[]
    rejects=Counter();distance_quota={'3-8km':.15,'8-15km':.35,'15-25km':.50}
    bins={'3-8km':(3000,8000),'8-15km':(8000,15000),'15-25km':(15000,25000)}
    counts=Counter();max_per_bin={name:round(weight*PLAN_OD_COUNT) for name,weight in distance_quota.items()}
    max_per_bin['15-25km']+=PLAN_OD_COUNT-sum(max_per_bin.values())
    grade_counter=Counter()
    for i in range(PLAN_MAX_TRIALS):
        if len(plan)>=PLAN_OD_COUNT:break
        available=[k for k in bins if counts[k]<max_per_bin[k]]
        if not available:break
        dbin=rng.choices(available,weights=[max_per_bin[k]-counts[k] for k in available],k=1)[0]
        effective=[grade_weights[c]*max(.0001,(1-grade_counter[c]/max(1,len(grade_pools[c])))) for c in active_grades]
        chosen_grade=rng.choices(active_grades,weights=effective,k=1)[0]
        target=rng.choice(grade_pools[chosen_grade])
        if target in used_targets:
            rejects['used_target']+=1;continue
        edge=edges[target]
        # 既考虑道路等级缺口，也保留第六、七轮已验证更有效的长边多顶点强化。
        pick=.20+min(2.5,edge['length']/220)*.22
        if target not in covered_all:pick*=1.30
        if edge['vertices']>=5:pick*=1.22
        if rng.random()>=min(.94,pick):continue
        origin,nverts=point_on_edge(edge,nodes)
        if origin is None:continue
        grid=tuple(int(k//2000) for k in local_meters(origin))
        if grid_count[grid]>=PLAN_MAX_ORIGINS_PER_2KM_GRID:
            rejects['grid_full']+=1;continue
        goal=None
        for _ in range(50):
            destedge=edges[rng.choice(ends)]
            dest=nodes[destedge['v']]
            km=geo_dist_m(origin,dest)
            if bins[dbin][0]<=km<bins[dbin][1] and destedge['v']!=edge['v']:
                goal=(destedge,dest,km);break
        if goal is None:
            rejects['distance_unavailable']+=1;continue
        destedge,dest,straight=goal
        if old.has(origin,dest) or new.has(origin,dest):
            rejects['duplicate_near_150m']+=1;continue
        route=path_astar(edge['v'],destedge['v'],nodes,adj)
        if route is None:
            rejects['unreachable']+=1;continue
        route=[target]+route
        length=sum(edges[t]['length'] for t in route)
        if length>72000 or length<.6*bins[dbin][0] or length>max(9000,3.5*straight):
            rejects['route_detour']+=1;continue
        uncovered=set(route)-covered_slot
        incremental=uncovered-planned_slot
        if len(incremental)<PLAN_MIN_NOVEL_SLOT_EDGES or len(incremental)<max(3,math.ceil(.10*len(route))):
            rejects['predicted_overlap']+=1;continue
        ag=wgs_to_gcj(*origin);bg=wgs_to_gcj(*dest)
        rec={'od_id':f'shenzhen_{TARGET_SLOT}_{len(plan)+1:05d}',
             'origin_gcj':f'{ag[0]:.6f},{ag[1]:.6f}',
             'destination_gcj':f'{bg[0]:.6f},{bg[1]:.6f}',
             'target_edge_order':target,'partner_edge_order':destedge['eo'],
             'approx_distance_m':round(straight),'planning_slot':TARGET_SLOT}
        plan.append(rec);new.add(origin,dest);used_targets.add(target);grid_count[grid]+=1
        planned_slot.update(uncovered);counts[dbin]+=1;grade_counter[edge['class']]+=1
        if len(plan)%200==0:
            print(f'[离线规划] 已生成{len(plan)}/{PLAN_OD_COUNT}，估计新增候选时段边{len(planned_slot):,}，尝试{i+1:,}次',flush=True)
    print(f'[离线规划] 生成{len(plan)}/{PLAN_OD_COUNT}条；距离分层{dict(counts)}；近似拒绝{rejects["duplicate_near_150m"]}；路网预测新增边{len(planned_slot):,}（非实测）',flush=True)
    if len(plan)<PLAN_OD_COUNT:
        raise RuntimeError(f'{TARGET_SLOT}时段仅生成{len(plan)}条候选，少于计划要求{PLAN_OD_COUNT}条；为避免候选耗尽，本次不开始真实API采集。')
    return plan, {'generated_od_count':len(plan),'distance_bins':dict(counts),
                  'origin_grid_count':len(grid_count),'predicted_new_slot_edges':len(planned_slot),
                  'rejections':dict(rejects),'historical_same_slot_ods':len(pairs),
                  'target_edge_min_length_m':PLAN_MIN_TARGET_LENGTH_M,'prefer_vertices_ge5':PLAN_PREFER_GE5_VERTICES,
                  'target_grade_counts':dict(grade_counter),'grade_priority_diagnostic':grade_stats}



# ------------------ 多时段计划：按预计3小时窗口+45分钟离线规划缓冲分配候选 ------------------
SLOT_PLAN_BUFFER_MINUTES = 45
PLAN_CANDIDATE_MULTIPLIER = 1.15


def next_slot_boundary(t):
    """返回北京时间下一个交通时段边界。"""
    for hour in (7,10,17,20,22):
        boundary=t.replace(hour=hour,minute=0,second=0,microsecond=0)
        if boundary>t:return boundary
    tomorrow=t.date().toordinal()+1
    from datetime import date
    return datetime.combine(date.fromordinal(tomorrow),datetime.min.time(),tzinfo=t.tzinfo).replace(hour=7)


def slot_duration_map(start,minutes):
    """统计指定时间窗口与各交通时段的交集秒数。"""
    from datetime import timedelta
    end=start+timedelta(minutes=minutes)
    cursor=start
    durations=Counter()
    while cursor<end:
        slot=traffic_slot(cursor)
        boundary=next_slot_boundary(cursor)
        seg_end=min(end,boundary)
        seconds=max(0.0,(seg_end-cursor).total_seconds())
        durations[slot]+=seconds
        if seg_end<=cursor:break
        cursor=seg_end
    return dict(durations)


def allocate_slot_requests(durations,total_requests):
    """按各时段时长比例分配整数请求预算，确保总和严格等于请求上限。"""
    total_seconds=sum(durations.values())
    if total_seconds<=0:raise ValueError('采集窗口没有有效时段')
    raw={slot:total_requests*seconds/total_seconds for slot,seconds in durations.items()}
    budgets={slot:int(math.floor(value)) for slot,value in raw.items()}
    remain=total_requests-sum(budgets.values())
    for slot,_ in sorted(raw.items(),key=lambda kv:kv[1]-math.floor(kv[1]),reverse=True)[:remain]:
        budgets[slot]+=1
    return budgets



def plan_region(region,dbpath,speedfile,folder):
    global TARGET_SLOT, PLAN_OD_COUNT
    roadsha=sha(dbpath)
    if roadsha!=EXPECTED_SQLITE_SHA256:
        raise ValueError(f'深圳SQLite版本不符，禁止混合edge_order，实际: {roadsha}')
    planning_start=datetime.now(ZoneInfo('Asia/Shanghai'))
    initial_slot=traffic_slot(planning_start)
    TARGET_SLOT=initial_slot
    covered_all,_,covered_by_slot,sources=historical_coverage(region,speedfile)
    edge_types=read_edge_types(dbpath)
    if len(edge_types)!=176971:
        print(f'[核验] 当前路网共有{len(edge_types):,}条有向边，与历史176,971不同；只接受已校验的SQLite版本',flush=True)
    diagnosis=road_grade_diagnosis(folder,edge_types,covered_all,covered_by_slot,'采前',initial_slot)
    filename=folder/'od_plan.csv';metadata=folder/'round_meta.json'
    if filename.exists()!=metadata.exists():
        raise RuntimeError('OD计划与元数据只有一份存在，拒绝猜测断点信息或覆盖')
    if filename.exists():
        meta=json.loads(metadata.read_text(encoding='utf-8'))
        if meta.get('source_sqlite_sha256')!=roadsha or meta.get('source_od_sha256')!=sha(filename):
            raise ValueError('当前RUN_ID对应旧路网/旧OD版本，请更换RUN_ID，不能覆盖')
        if (meta.get('max_total_requests')!=MAX_TOTAL_API_REQUESTS
                or abs(float(meta.get('collect_hours_total', -1))-COLLECT_HOURS_TOTAL)>1e-9
                or meta.get('history_rounds')!=list(HISTORY_ROUNDS)):
            raise ValueError('同RUN_ID的时长/请求上限/历史批次发生变化，拒绝混用')
        with filename.open('r',encoding='utf-8-sig',newline='') as f:od=list(csv.DictReader(f))
        if not od or list(od[0])!=PLAN_FIELDS:raise ValueError('OD字段结构与既有采集器不兼容')
        TARGET_SLOT=meta.get('target_slot')
        if TARGET_SLOT not in SLOT_LIST:raise ValueError('已有批次初始时段不合法')
        if any(r.get('planning_slot') not in meta.get('planning_slots',[]) for r in od):
            raise ValueError('OD计划包含未登记的规划时段')
        print(f'[离线规划] 复用上次已生成的{len(od)}条多时段OD，继续同一RUN_ID',flush=True)
    else:
        collection_minutes=COLLECT_HOURS_TOTAL*60
        # 用3小时窗口外加45分钟缓冲规划，避免离线规划耗时导致跨入下一时段后没有对应候选。
        collection_durations=slot_duration_map(planning_start,collection_minutes)
        planning_durations=slot_duration_map(planning_start,collection_minutes+SLOT_PLAN_BUFFER_MINUTES)
        slot_budgets=allocate_slot_requests(collection_durations,MAX_TOTAL_API_REQUESTS)
        plans=[];planning_details={};candidate_counts={};planned_budgets={}
        for slot in planning_durations:
            TARGET_SLOT=slot
            base_quota=slot_budgets.get(slot,0)
            # 额外45分钟只作为离线规划耗时缓冲，不从正式3小时中扣除；
            # 若缓冲窗口跨入新时段，也预先生成该时段候选，防止切换后无计划可用。
            extra_seconds=max(0.0,planning_durations.get(slot,0)-collection_durations.get(slot,0))
            extra_quota=int(math.ceil(MAX_TOTAL_API_REQUESTS*extra_seconds/(COLLECT_HOURS_TOTAL*60*60)))
            quota=base_quota+extra_quota
            PLAN_OD_COUNT=max(quota+80,int(math.ceil(quota*PLAN_CANDIDATE_MULTIPLIER)))
            candidate_counts[slot]=PLAN_OD_COUNT;planned_budgets[slot]=quota
            print(f'[多时段规划] {slot}: 正式窗口预算{base_quota}次，规划缓冲预算{extra_quota}次，'
                  f'候选OD目标{PLAN_OD_COUNT}条',flush=True)
            slot_plan,details=make_plan(region,dbpath,covered_all,covered_by_slot.get(slot,set()))
            if len(slot_plan)<quota:
                raise RuntimeError(f'{slot}候选OD仅{len(slot_plan)}条，低于该时段请求预算{quota}，停止且未调用API')
            plans.extend(slot_plan)
            planning_details[slot]=details
        TARGET_SLOT=initial_slot
        PLAN_OD_COUNT=len(plans)
        od=plans  # 修复：新建多时段计划后，继续使用计划列表做数量、去重和采集前校验
        if len(plans)<MAX_TOTAL_API_REQUESTS:
            raise RuntimeError(f'多时段候选OD总数{len(plans)}少于请求上限{MAX_TOTAL_API_REQUESTS}，停止且未调用API')
        with filename.open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.DictWriter(f,fieldnames=PLAN_FIELDS);w.writeheader();w.writerows(plans)
        meta={'region':region,'strategy':'secondary/tertiary/primary优先＋按实际交通时段分层规划＋长走廊多顶点强化',
              'target_slot':initial_slot,'planning_slots':list(planning_durations),
              'sampling_mode':'multi_slot_by_china_time','source_sqlite_sha256':roadsha,
              'source_od_csv':str(filename.resolve()),'source_od_sha256':sha(filename),
              'od_count':len(plans),'history_rounds':list(HISTORY_ROUNDS),
              'history_sources':sources,'old_qualified_all_edges':len(covered_all),
              'old_qualified_slot_edges':len(covered_by_slot.get(initial_slot,set())),
              'old_qualified_by_slot':{k:len(v) for k,v in covered_by_slot.items()},
              'latest_history_round_included':HISTORY_ROUNDS[-1] if HISTORY_ROUNDS else None,
              'planning':planning_details,'collection_slot_durations_seconds':collection_durations,
              'planning_slot_durations_seconds':planning_durations,
              'slot_request_budgets':slot_budgets,'slot_planned_request_budgets':planned_budgets,
              'slot_candidate_counts':candidate_counts,
              'grade_audit_file':'道路等级覆盖率_采前.csv',
              'grade_audit_all_qualified_edges':diagnosis['qualified_all'],
              'max_total_requests':MAX_TOTAL_API_REQUESTS,
              'collect_hours_total':COLLECT_HOURS_TOTAL,
              'min_seconds_between_request_starts':MIN_SECONDS_BETWEEN_REQUEST_STARTS,
              'planning_started_at_china':planning_start.isoformat(timespec='seconds'),
              'planning_buffer_minutes':SLOT_PLAN_BUFFER_MINUTES,
              'preflight_time_china':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds')}
        metadata.write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
    if len(od)<MAX_TOTAL_API_REQUESTS:raise RuntimeError('候选OD条数少于请求上限；停止')
    if len({r['od_id'] for r in od})!=len(od):raise ValueError('OD编号重复')
    # 按规划时段分别核对历史近似重复；允许同一路线在不同时间段重复观测。
    hist_by_slot=defaultdict(lambda:NearOD(NEAR_DUP_RADIUS_M))
    existing_by_slot=defaultdict(lambda:NearOD(NEAR_DUP_RADIUS_M))
    targets_by_slot=defaultdict(set)
    for slot in meta.get('planning_slots',[]):
        for _,a,b in hist_successful_od_pairs(region,slot):
            hist_by_slot[slot].add(gcj_to_wgs(*a),gcj_to_wgs(*b))
    for r in od:
        slot=r['planning_slot']
        a=gcj_to_wgs(*map(float,r['origin_gcj'].split(',')))
        b=gcj_to_wgs(*map(float,r['destination_gcj'].split(',')))
        eo=int(r['target_edge_order'])
        if hist_by_slot[slot].has(a,b) or existing_by_slot[slot].has(a,b) or eo in targets_by_slot[slot]:
            raise ValueError(f'{slot}计划内OD历史近似重复、相互重复或目标边重复：{r["od_id"]}')
        targets_by_slot[slot].add(eo);existing_by_slot[slot].add(a,b)
    counts=Counter(r['planning_slot'] for r in od)
    print(f'[{region}] 已核对{len(od)}组多时段候选，按时段数量={dict(counts)}；'
          f'各时段历史/计划近似重复OD=0；历史全时段合格边{len(covered_all):,}',flush=True)
    return od,covered_all,covered_by_slot.get(TARGET_SLOT,set()),covered_by_slot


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


def build_historical_near_od_by_slot(region):
    """各时段历史成功OD的150米近似索引；只读原始批次及前八轮日志。"""
    byslot=defaultdict(lambda: NearOD(OD_NEAR_DUP_RADIUS_M))
    counts=Counter()
    for label,a,b in hist_successful_od_pairs(region, only_slot=None):
        byslot[label].add(gcj_to_wgs(*a),gcj_to_wgs(*b))
        counts[label]+=1
    print('[历史去重] 分时段成功OD数量：', dict(counts),flush=True)
    return byslot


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
    """按 (edge_order,实际请求时段) 分开聚合，禁止跨时段拼点凑够>=5的门槛。"""
    inp=folder/'point_hits.csv'
    if not inp.exists():
        return dict(total_edges=0,total_edge_slots=0,qualified_edges=0,qualified_edge_slots=0,
                    truly_new_qualified_edges=0,repeated_old_qualified_edges=0,slots_in_output=[])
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
                    label=traffic_slot(ts)
                    speed=float(r['speed_kmh'])
                    if math.isfinite(speed) and 0<speed<=130:
                        groups[(int(r['edge_order']),label)].append((speed,r['traffic_status'],ts))
            except (ValueError,TypeError,KeyError): pass
    out=folder/f'{region}_timeslot_edge_speed_INCREMENT.csv'
    qualified_pairs=set();rounds=set()
    with out.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['edge_order','slot_label','taken_at','speed_kmh','speed_p90_kmh',
                                   'sample_pts','traffic_status','source','round_tag'])
        for (eo,label),arr in sorted(groups.items()):
            speeds=[s for s,_,_ in arr]
            status=Counter(st for _,st,_ in arr if st).most_common(1)
            timestamps=sorted(ts for _,_,ts in arr)
            ts=timestamps[len(timestamps)//2]
            rounds.add(label)
            if len(arr)>=SAMPLE_PTS_QUALITY: qualified_pairs.add((eo,label))
            w.writerow((eo,label,ts.isoformat(timespec='seconds'),round(statistics.median(speeds),2),
                        round(sorted(speeds)[math.ceil(0.9*len(speeds))-1],2),len(arr),status[0][0] if status else '',
                        'grid',RUN_ID))
    unique_edges={eo for eo,_ in groups}
    qualified_edges={eo for eo,_ in qualified_pairs}
    print(f'[{region}] 速度候选 {len(groups):,}条边-时段（{len(unique_edges):,}条唯一边）；'
          f'本轮>=5点合格边-时段 {len(qualified_pairs):,}；'
          f'全时段首次合格边 {len(qualified_edges-old_covered):,}',flush=True)
    print(f'[{region}] 输出：{out}',flush=True)
    return dict(total_edges=len(unique_edges),total_edge_slots=len(groups),
                qualified_edges=len(qualified_edges),qualified_edge_slots=len(qualified_pairs),
                truly_new_qualified_edges=len(qualified_edges-old_covered),
                repeated_old_qualified_edges=len(qualified_edges&old_covered),
                slots_in_output=sorted(rounds))




def collect_region(region,dbpath,folder,od,old_all,old_slot,old_by_slot,amap,key):
    from datetime import timedelta
    meta_path=folder/'round_meta.json'
    meta=json.loads(meta_path.read_text(encoding='utf-8'))
    now=datetime.now(ZoneInfo('Asia/Shanghai'))
    # 断点恢复时沿用第一次正式采集开始时间；新批次则等空间索引和历史去重索引准备好后再启动180分钟计时。
    if meta.get('collection_started_at_china'):
        cutoff=datetime.fromisoformat(meta['collection_started_at_china'])+timedelta(hours=COLLECT_HOURS_TOTAL)
        if now>=cutoff:
            print('本RUN_ID累计180分钟采集窗口已结束；可直接验收，不再发送API',flush=True)
            return make_validation(folder,region,old_all,old_slot,old_by_slot,0,0,0,'time_budget_already_exhausted',now)
    indexpath=folder/'edge_rtree_cache.sqlite'
    idx=build_index(dbpath,indexpath,meta['source_sqlite_sha256'])
    idx.execute('ATTACH DATABASE ? AS road',(dbpath.as_uri()+'?mode=ro',))
    log_file=folder/'od_progress.csv';hits_file=folder/'point_hits.csv'
    attempted=set();prior_count=0;last_start=None
    if log_file.is_file():
        with log_file.open('r',encoding='utf-8-sig',newline='') as f:
            for row in csv.DictReader(f):
                if row['status']=='request_started':
                    attempted.add(row['od_id']);prior_count+=1
                    try:last_start=datetime.fromisoformat(row['taken_at'])
                    except (KeyError,TypeError,ValueError):pass
                elif row['status'] in ('ok','transport_error','api_failed','processing_error'):
                    attempted.add(row['od_id'])
    queues=defaultdict(list)
    for item in od:queues[item['planning_slot']].append(item)
    cursors=Counter()
    # 每个实际时段分别建立历史OD近似索引；不同时间段可以重复采同一路线。
    history_near=build_historical_near_od_by_slot(region)
    for other in ROOT.parent.iterdir():
        if not other.is_dir() or other==ROOT:continue
        of=other/region;pp=of/'od_plan.csv';lg=of/'od_progress.csv';mp=of/'round_meta.json'
        if not (pp.exists() and lg.exists() and mp.exists()):continue
        try:
            info=json.loads(mp.read_text(encoding='utf-8'))
            if info.get('source_sqlite_sha256')!=meta['source_sqlite_sha256']:continue
            with pp.open(encoding='utf-8-sig',newline='') as f:
                pmap={r['od_id']:r for r in csv.DictReader(f)}
            with lg.open(encoding='utf-8-sig',newline='') as f:
                for row in csv.DictReader(f):
                    if row.get('status')!='ok' or row.get('od_id') not in pmap:continue
                    tm=datetime.fromisoformat(row['taken_at']);z=pmap[row['od_id']]
                    a=gcj_to_wgs(*map(float,z['origin_gcj'].split(',')))
                    b=gcj_to_wgs(*map(float,z['destination_gcj'].split(',')))
                    history_near[traffic_slot(tm)].add(a,b)
        except (OSError,ValueError,KeyError,json.JSONDecodeError):
            print(f'[历史检查] 发现不可读的旧批次进度：{of}，该文件未用于近似去重',flush=True)
    if not meta.get('collection_started_at_china'):
        now=datetime.now(ZoneInfo('Asia/Shanghai'))
        meta['collection_started_at_china']=now.isoformat(timespec='seconds')
        meta_path.write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
    cutoff=datetime.fromisoformat(meta['collection_started_at_china'])+timedelta(hours=COLLECT_HOURS_TOTAL)
    if datetime.now(ZoneInfo('Asia/Shanghai'))>=cutoff:
        idx.close()
        print('索引准备期间采集窗口已过期；本次未发送API请求。',flush=True)
        return make_validation(folder,region,old_all,old_slot,old_by_slot,0,0,0,'time_budget_already_exhausted',datetime.now(ZoneInfo('Asia/Shanghai')))
    print(f'[{region}] 正式180分钟采集窗口：{meta["collection_started_at_china"]} → {cutoff.isoformat(timespec="seconds")}',flush=True)
    print(f'[{region}] 本批累计API请求{prior_count}/{MAX_TOTAL_API_REQUESTS}；'
          f'多时段候选OD={dict((k,len(v)) for k,v in queues.items())}',flush=True)
    success=failed=skipped=0;streak=0;reason='od_exhausted';begin=time.monotonic()
    active_slot=None;last_now=now
    try:
        with hits_file.open('a',encoding='utf-8-sig',newline='') as hf, log_file.open('a',encoding='utf-8-sig',newline='') as lf:
            hw=csv.writer(hf);lw=csv.writer(lf)
            if hits_file.stat().st_size==0:hw.writerow(['od_id','edge_order','speed_kmh','traffic_status'])
            if log_file.stat().st_size==0:lw.writerow(['od_id','taken_at','status','hit_count','infocode'])
            while True:
                if prior_count+success+failed>=MAX_TOTAL_API_REQUESTS:
                    reason='request_cap';break
                now=datetime.now(ZoneInfo('Asia/Shanghai'));last_now=now
                remaining=(cutoff-now).total_seconds()
                if remaining<=REQUEST_TIMEOUT_MARGIN_S:
                    reason='time_budget';break
                if last_start:
                    wait=max(0,MIN_SECONDS_BETWEEN_REQUEST_STARTS-(now-last_start).total_seconds())
                    if wait:
                        if wait+REQUEST_TIMEOUT_MARGIN_S>=remaining:
                            reason='time_budget';break
                        time.sleep(wait)
                now=datetime.now(ZoneInfo('Asia/Shanghai'));last_now=now
                if (cutoff-now).total_seconds()<=REQUEST_TIMEOUT_MARGIN_S:
                    reason='time_budget';break
                actual_slot=traffic_slot(now)
                if actual_slot!=active_slot:
                    if actual_slot not in queues:
                        boundary=next_slot_boundary(now)
                        next_slot=traffic_slot(boundary+timedelta(seconds=1))
                        if next_slot in queues and boundary<cutoff:
                            wait_s=max(1.0,(boundary-now).total_seconds())
                            print(f'[时段保护] 当前{actual_slot}未生成候选；等待至{next_slot}时段开始，不错用其他时段OD。',flush=True)
                            time.sleep(min(60.0,wait_s));continue
                        reason='no_plan_for_actual_slot'
                        print(f'[时段保护] 当前时段{actual_slot}及其后续时段均无专属OD计划；安全停止且不跨时段误标。',flush=True)
                        break
                    print(f'[时段] 当前北京时间{now.isoformat(timespec="seconds")}，切换至{actual_slot}专属候选；'
                          f'该时段候选{len(queues[actual_slot])}条，按实际时段独立记录。',flush=True)
                    active_slot=actual_slot
                q=queues[actual_slot]
                item=None
                while cursors[actual_slot]<len(q):
                    candidate=q[cursors[actual_slot]];cursors[actual_slot]+=1
                    oid=candidate['od_id']
                    if oid in attempted:continue
                    a0=gcj_to_wgs(*map(float,candidate['origin_gcj'].split(',')))
                    b0=gcj_to_wgs(*map(float,candidate['destination_gcj'].split(',')))
                    if history_near[actual_slot].has(a0,b0):
                        skipped+=1;continue
                    item=candidate;break
                if item is None:
                    boundary=next_slot_boundary(now)
                    next_slot=traffic_slot(boundary+timedelta(seconds=1))
                    if next_slot in queues and boundary<cutoff:
                        wait_s=max(1.0,(boundary-now).total_seconds())
                        print(f'[候选结束] {actual_slot}候选已耗尽；等待{next_slot}时段专属计划启用。',flush=True)
                        time.sleep(min(60.0,wait_s));continue
                    reason='slot_candidates_exhausted'
                    print(f'[候选结束] {actual_slot}时段专属候选已耗尽，且没有后续计划可用。',flush=True)
                    break
                oid=item['od_id']
                a=gcj_to_wgs(*map(float,item['origin_gcj'].split(',')))
                b=gcj_to_wgs(*map(float,item['destination_gcj'].split(',')))
                ts=now.isoformat(timespec='seconds');last_start=now
                lw.writerow((oid,ts,'request_started',0,''));lf.flush();attempted.add(oid)
                try:
                    data=amap.fetch_route(key,item['origin_gcj'],item['destination_gcj'],
                                          strategy_name=ROUTE_STRATEGY,api=API_VERSION)
                except KeyboardInterrupt:
                    reason='user_interrupted';print('[采集] 收到中断信号，当前日志保留',flush=True);break
                except Exception as ex:
                    failed+=1;streak+=1
                    lw.writerow((oid,ts,'transport_error',0,type(ex).__name__));lf.flush()
                    if streak>=MAX_CONSECUTIVE_FAILURES:
                        reason='too_many_consecutive_errors';break
                    continue
                if not isinstance(data,dict) or data.get('status')!='1':
                    code=str(data.get('infocode') or 'unknown') if isinstance(data,dict) else 'invalid_response'
                    failed+=1;streak+=1
                    lw.writerow((oid,ts,'api_failed',0,code));lf.flush()
                    print(f'[高德API] 请求失败 infocode={code}',flush=True)
                    if code.startswith('100') or code.startswith('200'):
                        reason='api_limit_or_auth';break
                    if streak>=MAX_CONSECUTIVE_FAILURES:
                        reason='too_many_consecutive_errors';break
                    continue
                streak=0
                try:
                    hits,npts,nmatched=route_hits(data.get('paths',[]),idx,dbpath)
                except Exception as ex:
                    failed+=1;streak+=1
                    lw.writerow((oid,ts,'processing_error',0,type(ex).__name__));lf.flush()
                    if streak>=MAX_CONSECUTIVE_FAILURES:
                        reason='too_many_consecutive_errors';break
                    continue
                for edge,speed,status in hits:hw.writerow((oid,edge,speed,status))
                hf.flush();lw.writerow((oid,ts,'ok',len(hits),''));lf.flush()
                history_near[actual_slot].add(a,b)
                success+=1
                if success==1 or (success+failed)%PRINT_EVERY_N_REQUESTS==0:
                    print(f'[采集] 已完成本次{success+failed}次 / 累计{prior_count+success+failed}次；'
                          f'成功{success}失败{failed}，最新路径点{npts}匹配点{nmatched}，'
                          f'本次运行{(time.monotonic()-begin)/60:.1f}分钟，时段={actual_slot}',flush=True)
    finally:
        idx.close()
    print(f'[采集结束] 原因={reason}；本次成功{success}、失败{failed}，'
          f'耗时{(time.monotonic()-begin)/60:.2f}分钟，跳过时段近似重复{skipped}条',flush=True)
    return make_validation(folder,region,old_all,old_slot,old_by_slot,success,failed,skipped,reason,last_now)


def make_validation(folder,region,old_all,old_slot,old_by_slot,success,failed,skipped,stop_reason,last_time):
    stats=finalize_hits(folder,region,None,old_all)
    new_slot=set();new_all=set();new_by_slot=defaultdict(set)
    increment=folder/f'{region}_timeslot_edge_speed_INCREMENT.csv'
    if increment.exists():_qualified_csv(increment,region,new_all,new_slot,new_by_slot)
    totalrequests=0;allok=0;allfailed=0;successful_by_slot=Counter()
    log=folder/'od_progress.csv'
    if log.exists():
        with log.open('r',encoding='utf-8-sig',newline='') as f:
            for r in csv.DictReader(f):
                totalrequests+=r.get('status')=='request_started'
                if r.get('status')=='ok':
                    allok+=1
                    try:successful_by_slot[traffic_slot(datetime.fromisoformat(r['taken_at']))]+=1
                    except (KeyError,ValueError):pass
                allfailed+=r.get('status') in ('api_failed','transport_error','processing_error')
    slots=('morning','noon','evening','evening_late','night')
    actual_new={k:len(new_by_slot[k]-old_by_slot.get(k,set())) for k in slots}
    after_counts={k:len(new_by_slot[k]|old_by_slot.get(k,set())) for k in slots}
    out={'region':region,'result':'COLLECTED_NOT_FULL_COVERAGE',
         'strategy':'secondary/tertiary/primary优先＋多时段独立规划＋长走廊多顶点强化',
         'sampling_mode':'multi_slot_by_china_time','planning_slot':TARGET_SLOT,
         'planning_slots':json.loads((folder/'round_meta.json').read_text(encoding='utf-8')).get('planning_slots',[]),
         'request_success_this_run':success,'request_failed_this_run':failed,
         'requested_cumulative':totalrequests,'successful_cumulative':allok,'failed_cumulative':allfailed,
         'successful_od_by_actual_slot':dict(successful_by_slot),
         'previous_successful_od_skipped':skipped,'stop_reason':stop_reason,
         'old_qualified_edge_count_all':len(old_all),'old_qualified_edge_count_planning_slot':len(old_slot),
         'old_qualified_by_slot':{k:len(old_by_slot.get(k,set())) for k in slots},
         'old_unrecognized_slot_counts':{k:len(v) for k,v in old_by_slot.items() if k not in slots},
         'qualified_edges_in_increment':len(new_all),
         'qualified_edge_slots_in_increment':stats['qualified_edge_slots'],
         'new_qualified_edge_count_all':len(new_all-old_all),
         'new_qualified_by_actual_slot':actual_new,
         'qualified_after_by_slot':after_counts,
         'repeated_old_qualified_edges':len(new_all&old_all),
         'edges_in_increment':stats['total_edges'],'edge_slots_in_increment':stats['total_edge_slots'],
         'speed_slots_in_increment':stats.get('slots_in_output',[]),
         'source_sqlite_sha256':EXPECTED_SQLITE_SHA256,
         'notes':['所有实际请求按北京时间判定时段；跨时段边-时段分别汇总，不跨时段凑5点',
                  '每个计划时段分别依据该时段历史覆盖缺口生成候选；跨时段时切换到对应时段专属候选',
                  '新增合格边基于原始速度+前八轮，不覆盖任何历史速度增量',
                  '合格标准sample_pts>=5且0<speed_kmh<=130，并非车载GPS实测车辆数',
                  '各时段分别规划候选，跨时段切换后使用对应时段候选；不跨时段凑点',
                  '180分钟为累计采集窗口上限；最多1300次API请求，可能提前停止']}
    (folder/'collection_validation.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
    print(f'[验收] 累计请求{totalrequests}，新增全时段合格边{len(new_all-old_all)}；'
          f'各实际时段新增合格边={actual_new}（相对前八轮）',flush=True)
    return out



def evaluate_batch(folder,od,region):
    hitfile=folder/'point_hits.csv';log=folder/'od_progress.csv'
    if not hitfile.is_file() or not log.is_file():return
    statuses={}
    with log.open('r',encoding='utf-8-sig',newline='') as f:
        for r in csv.DictReader(f):
            statuses[r['od_id']]=r['status']
    wanted={r['od_id']:int(r['target_edge_order']) for r in od}
    point_counts=Counter()
    with hitfile.open('r',encoding='utf-8-sig',newline='') as f:
        for r in csv.DictReader(f):
            if statuses.get(r['od_id'])=='ok':
                try:
                    if int(r['edge_order'])==wanted.get(r['od_id']):point_counts[r['od_id']]+=1
                except (KeyError,ValueError,TypeError):pass
    rows=[]
    for r in od:
        oid=r['od_id'];pts=point_counts[oid]
        rows.append({'od_id':oid,'planning_slot':r.get('planning_slot',''),
                     'status':statuses.get(oid,'not_requested'),
                     'target_edge_order':r['target_edge_order'],'target_match_points':pts,
                     'target_hit_at_least_once':int(pts>0),
                     'target_qualified_in_one_od':int(pts>=SAMPLE_PTS_QUALITY)})
    with (folder/'pilot_od_target_hits.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
    valid=[r for r in rows if r['status']=='ok']
    plan_slots=sorted({r.get('planning_slot','') for r in od})
    by_slot={}
    for slot in plan_slots:
        part=[r for r in valid if r.get('planning_slot')==slot]
        hit=sum(r['target_hit_at_least_once'] for r in part)
        qualified=sum(r['target_qualified_in_one_od'] for r in part)
        by_slot[slot]={'successful_ods':len(part),'target_hit_at_least_once_ods':hit,
                       'target_5_match_points_in_one_od':qualified,
                       'target_hit_rate':round(hit/len(part),4) if part else None,
                       'target_5pt_rate':round(qualified/len(part),4) if part else None}
    report={'strategy':'secondary/tertiary/primary优先＋多时段独立规划＋长走廊多顶点强化','planning_slot':TARGET_SLOT,
            'planning_slots':plan_slots,'by_planning_slot':by_slot,
            'sampling_mode':'multi_slot_by_china_time',
            'candidate_ods':len(od),'successful_ods':len(valid),
            'target_hit_at_least_once_ods':sum(r['target_hit_at_least_once'] for r in valid),
            'target_5_match_points_in_one_od':sum(r['target_qualified_in_one_od'] for r in valid),
            'target_hit_rate_successful_ods':round(sum(r['target_hit_at_least_once'] for r in valid)/len(valid),4) if valid else None,
            'target_5pt_rate_successful_ods':round(sum(r['target_qualified_in_one_od'] for r in valid)/len(valid),4) if valid else None,
            'notes':'仅统计成功OD的目标边实测落点，不把候选目标边顶点数当作匹配点数'}
    (folder/'pilot_quality_report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('[目标道路验收]',report,flush=True)


# 若同RUN_ID已有规划，恢复原始计划时段与计划队列；否则按当前北京时间生成3小时多时段计划。
_meta_existing=ROOT/'shenzhen'/'round_meta.json'
if _meta_existing.is_file():
    _resume_metadata=json.loads(_meta_existing.read_text(encoding='utf-8'))
    TARGET_SLOT=_resume_metadata.get('target_slot')
    if TARGET_SLOT not in SLOT_LIST:
        raise ValueError('已有批次元数据中的初始时段不合法，不允许覆盖')
else:
    TARGET_SLOT=traffic_slot(datetime.now(ZoneInfo('Asia/Shanghai')))
print('数据目录：',BASE,'\n新采集批次：',ROOT,'\n模式：',MODE,
      '\n初始北京时间时段：',TARGET_SLOT,'\n正式采集：最多180分钟、1300次请求；按时段独立规划并自动切换。',flush=True)
if MODE not in ('collect','preview'):raise ValueError('MODE只能collect或preview')
if REGIONS!=('shenzhen',):raise ValueError('本程序只针对深圳数据')

# 启动阶段一次性确认许可并输入Key；离线诊断与多时段规划完成后自动采集。
if MODE=='collect':
    if not CONFIRM_DERIVED_DATA_RIGHTS:
        raise PermissionError('确认拥有数据存储及衍生使用许可后，将CONFIRM_DERIVED_DATA_RIGHTS设为True，才能开启API。')
    print('[启动确认] 输入完成后可离开电脑：自动完成道路等级诊断、多时段OD规划、采集和验收。',flush=True)
    confirm=input(f'允许离线规划成功后自动采集最多{COLLECT_HOURS_TOTAL*60:g}分钟、累计最多{MAX_TOTAL_API_REQUESTS}次高德API请求；确认许可与配额，输入 YES：').strip().upper()
    if confirm!='YES':raise RuntimeError('未确认，未发送API请求')
    amap=load_route_module()
    key=getpass.getpass('现在输入高德Web服务Key（不保存，后续不再询问）：').strip()
    if not key:raise ValueError('Key不能为空')
    print('[启动确认] Key仅保留内存。自动诊断和规划结束后立即采集，不再弹出输入框。',flush=True)

prepared=[]
for region in REGIONS:
    dbpath=BASE/'sqlite_new_version'/f'{region}.sqlite'
    if not dbpath.is_file():raise FileNotFoundError(dbpath)
    speedfile=find_speed(region)
    folder=ROOT/region;folder.mkdir(parents=True,exist_ok=True)
    od,old_all,old_slot,old_by_slot=plan_region(region,dbpath,speedfile,folder)
    prepared.append((region,dbpath,folder,od,old_all,old_slot,old_by_slot))

if MODE=='collect':
    print('[自动启动] 多时段离线规划完成；最多180分钟、最多1300次请求。时段切换时自动切换对应候选计划。',flush=True)
    for region,dbpath,folder,od,old_all,old_slot,old_by_slot in prepared:
        collect_region(region,dbpath,folder,od,old_all,old_slot,old_by_slot,amap,key)
        evaluate_batch(folder,od,region)
        increment=folder/f'{region}_timeslot_edge_speed_INCREMENT.csv'
        if increment.is_file():
            added_all=set();added_by_slot=defaultdict(set);added_slot=set()
            _qualified_csv(increment,region,added_all,added_slot,added_by_slot)
            merged_by_slot={k:old_by_slot.get(k,set())|added_by_slot.get(k,set())
                            for k in set(old_by_slot)|set(added_by_slot)}
            road_grade_diagnosis(folder,read_edge_types(dbpath),old_all|added_all,merged_by_slot,'采后',TARGET_SLOT)
else:
    for region,dbpath,folder,od,old_all,old_slot,old_by_slot in prepared:
        print(f'[仅预览] 生成{len(od)}条多时段候选到{folder/"od_plan.csv"}，零API调用')
print('执行结束：源SQLite及既有八轮数据未被改写',flush=True)