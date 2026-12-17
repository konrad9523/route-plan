#[AI]
# A1 三地增强SQLite更新版：深圳原始速度+第1～9轮、南山区原始速度+第1～2轮、广东省原始速度。
# 复用已验证的高程/POI/红绿灯整合；只读所有原数据；本轮直接MODE='merge'自动执行完整审核+生成三地新库。
# 只读 sqlite_new_version + 各专项CSV/JSON；输出独立新库；不调用API、不重新匹配POI、不改变edge_order/路网拓扑。
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import Counter
import csv, hashlib, json, math, os, shutil, sqlite3, statistics, sys, traceback

# ================ 手动配置：先审核再整合 ================
MODE = 'merge'               # 'merge': 自动预审并生成三地全新SQLite；'audit': 仅列输入清单不合并
BASE_OVERRIDE = None         # 自动找项目根。若找不到填 r'D:\DDDesk\G4\route-plan-main (3)\route-plan-main\workspaces\A1_数据\01_路网清单'
REGIONS = ('nanshan', 'shenzhen', 'guangdong')
POI_RUN_NAME = None          # 不填=采用 04_POI完整明细整理 中最新 PASS 的 run_*；可明确填写 run_YYYY... 名称
SIGNAL_RUN_NAME = None       # 不填=采用 05_红绿灯重复计费专项核查 中最新的 PASS run_*
ALLOW_LATEST_PASS_AUTO = True  # 若存在多个PASS版本，是否自动采用最新一份；仍会把完整路径和SHA打印出来
MIN_SAMPLE_PTS = 5
MIN_VALID_SPEED_KMH = 0.0
MAX_VALID_SPEED_KMH = 130.0
CONFLICT_THRESHOLD_KMH = 10.0   # 同一时点多个合格来源速度差>10时，不选用该时点
EXPECTED = {
    'nanshan':  {'nodes':13357,   'edges':27893,   'sha256':'1b94be80c5a7b9a19e7dcf47e47f9f54a9f5001752f4e1052be21dbb7a0279ff'},
    'shenzhen': {'nodes':85709,   'edges':176971,  'sha256':'d9b9a750ae3c3a275f531047f063cea6b6639d2c3dfa28f075479287d3177777'},
    'guangdong':{'nodes':1072749, 'edges':2302459, 'sha256':'e68e47ab0b2a20f9d10c04adcb197ddd2b42783a4902d50af51fbb9b29a1e2fe'},
}
# 避免漏轮次、误读补采临时CSV；严格指定每区需要的批次。
SPEED_ROUNDS = {
    'nanshan':  ('speed_round_01','speed_round_02'),
    'shenzhen': ('speed_round_01','speed_round_02','speed_round_03','speed_round_04',
                 'speed_round_05_long_corridor_pilot_noon',
                 'speed_round_06_long_corridor_2h_noon',
                 'speed_round_07_auto_80min',
                 'speed_round_08_grade_targeted_150min_auto',
                 'speed_round_09_grade_slot_adaptive_180min'),
    'guangdong':(),
}
# 由深圳原始速度和第1～9轮独立批次验收得到；可检测漏轮、重算口径错误。
EXPECTED_SHENZHEN_ALL_QUALIFIED_EDGES = 30160
RAW_TIME_SLOTS = ('morning','morning_late','morning_late2','noon','evening','evening_late','night')
REQUIRED_SPEED = ('edge_order','slot_label','taken_at','speed_kmh','speed_p90_kmh',
                  'sample_pts','traffic_status','source','round_tag')
CN_TZ = timezone(timedelta(hours=8))
csv.field_size_limit(min(sys.maxsize,2**31-1))
if MODE not in ('audit','merge'):
    raise ValueError('MODE只能是 audit 或 merge')


def find_base():
    if BASE_OVERRIDE is not None:
        p=Path(BASE_OVERRIDE).expanduser().resolve()
        if not (p/'sqlite_new_version').is_dir(): raise FileNotFoundError(p/'sqlite_new_version')
        return p
    rel=Path('workspaces')/'A1_数据'/'01_路网清单'
    for p in (Path.cwd(), *Path.cwd().parents):
        if (p/rel/'sqlite_new_version').is_dir(): return (p/rel).resolve()
        if p.name=='01_路网清单' and (p/'sqlite_new_version').is_dir(): return p.resolve()
    raise FileNotFoundError('找不到A1路网目录，请设置 BASE_OVERRIDE；不自动跨盘搜索同名数据。')


def sha256(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for b in iter(lambda:f.read(8*1024*1024),b''): h.update(b)
    return h.hexdigest()


def jread(p):
    return json.loads(p.read_text(encoding='utf-8-sig'))


def require_file(p):
    p=Path(p)
    if not p.is_file(): raise FileNotFoundError('必需输入不存在：'+str(p))
    return p


def csv_iter(p,cols):
    with p.open('r',encoding='utf-8-sig',newline='') as f:
        rdr=csv.DictReader(f)
        if not rdr.fieldnames or not set(cols)<=set(rdr.fieldnames):
            raise ValueError(f'{p}缺少字段: {sorted(set(cols)-set(rdr.fieldnames or []))}')
        for n,r in enumerate(rdr,2): yield n,r


def choose_latest_pass(root,report_name,explicit,checker):
    root=Path(root)
    if explicit:
        dirs=[root/explicit]
    else:
        dirs=sorted((p for p in root.glob('run_*') if p.is_dir()),key=lambda p:p.name,reverse=True)
    candidates=[]; rejected=[]
    for d in dirs:
        f=d/report_name
        if not f.is_file():
            rejected.append(str(d)+' (no report)');continue
        try:
            report=jread(f)
            if checker(report):candidates.append((d,report))
            else:rejected.append(str(d)+' (not accepted)')
        except Exception as exc:rejected.append(str(d)+f' ({exc})')
    if not candidates:
        raise FileNotFoundError('无可用的PASS成果：'+str(root)+'；候选: '+str(rejected[:10]))
    if len(candidates)>1 and not ALLOW_LATEST_PASS_AUTO and not explicit:
        raise RuntimeError('发现多个PASS版本，请在POI_RUN_NAME/SIGNAL_RUN_NAME中指定：'+str([x[0] for x in candidates]))
    if len(candidates)>1:
        print(f'  [注意] {root.name}有{len(candidates)}个合格历史批次，选择最新 {candidates[0][0].name}')
    return candidates[0]


def check_report_sources(region,report):
    return report.get('source_sqlite_sha256')==EXPECTED[region]['sha256']


def strict_number(s,cast,what):
    try:
        v=cast(s)
        if isinstance(v,float) and not math.isfinite(v): raise ValueError()
        return v
    except (ValueError,TypeError,OverflowError):
        raise ValueError(f'{what}非法: {s!r}')


def normalize_time(s):
    try:
        dt=datetime.fromisoformat(s.strip().replace('Z','+00:00'))
        if dt.tzinfo is None:dt=dt.replace(tzinfo=CN_TZ) # 旧CSV时间按中国当地时间解释
        dt=dt.astimezone(CN_TZ)
        return int(dt.timestamp()),dt.isoformat(timespec='seconds')
    except (ValueError,TypeError,OverflowError):
        raise ValueError('速度采集时间无法解析：'+repr(s))


BASE=find_base()
DATA=BASE/'dem_poi'
ROOT_OUT=DATA/'16_三地九轮速度增强版整合'
RUN_ID='merge_9rounds_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f')
OUT=ROOT_OUT/RUN_ID
POI_PARENT=DATA/'04_POI完整明细整理'
CLASS_PARENT=DATA/'03_充电设施分类修复'
SIGNAL_PARENT=DATA/'05_红绿灯重复计费专项核查'
ELEV_PARENT=DATA/'02_高程坡度修复成果'
SPEED_BASE=DATA/'03_时段速度'/'03_时段速度'
SPEED_INCR=DATA/'07_增量时段速度采集'

poi_dir,poi_report=choose_latest_pass(POI_PARENT,'poi_full_detail_validation.json',POI_RUN_NAME,
    lambda r:r.get('result')=='PASS' and all(r.get('regions',{}).get(reg,{}).get('sqlite_check')=='PASS' and
                                   r.get('regions',{}).get(reg,{}).get('source_sqlite_sha256')==EXPECTED[reg]['sha256'] for reg in REGIONS))
signal_dir,signal_report=choose_latest_pass(SIGNAL_PARENT,'signal_duplicate_cost_summary.json',SIGNAL_RUN_NAME,
    lambda r:r.get('result')=='PASS' and all(r.get('regions',{}).get(reg,{}).get('result')=='PASS' and
                                         check_report_sources(reg,r['regions'][reg]) for reg in REGIONS))
# 从POI验收报告精确找到对应的分类批次；不另行使用“最新分类”冒险混版本。
class_rel=poi_report.get('catalogs',{}).get('charging_classified',{}).get('source_path')
if not class_rel: raise ValueError('POI验收报告缺少 charging_classified.source_path')
class_csv=Path(class_rel)
if not class_csv.is_absolute(): class_csv=BASE/Path(str(class_rel).replace('\\','/'))
class_dir=class_csv.parent
class_report=require_file(class_dir/'charging_classification_validation.json')
if jread(class_report).get('result')!='PASS':raise ValueError('对应充电分类批次未通过验收: '+str(class_dir))

PLAN={}
for reg in REGIONS:
    e=EXPECTED[reg]
    terrain_dir=ELEV_PARENT/reg
    terrain_report=require_file(terrain_dir/'elevation_recompute_validation.json')
    elev=jread(terrain_report)
    if not check_report_sources(reg,elev):raise ValueError('高程报告路网SHA版本不一致：'+reg)
    if elev.get('edges_total')!=e['edges'] or elev.get('nodes_total')!=e['nodes']:
        raise ValueError('高程报告的节点/边总数不一致：'+reg)
    if reg!='guangdong' and elev.get('result')!='PASS':raise ValueError('高程不是PASS：'+reg)
    if reg=='guangdong' and (elev.get('result')!='NEEDS_REVIEW' or
       elev.get('edge_status_counts',{}).get('degenerate_geometry')!=1):
        raise ValueError('广东高程状态不是已知的单条退化几何：请重新检查报告')
    sig_dir=signal_dir/reg
    files={
        'sqlite_source': BASE/'sqlite_new_version'/f'{reg}.sqlite',
        'terrain_nodes': terrain_dir/'node_elevations_recomputed.csv',
        'terrain_edges': terrain_dir/'edge_slopes_recomputed.csv',
        'terrain_report': terrain_report,
        'charging_links_all': poi_dir/reg/'amap_charging_edge_links_full.csv',
        'scenic_links_all': poi_dir/reg/'amap_scenic_edge_links_full.csv',
        'charging_links_filtered': class_dir/f'{reg}_car_charging_edge_links.csv',
        'charging_links_review': class_dir/f'{reg}_charging_links_need_review.csv',
        'signal_edges': sig_dir/'signal_effective_edge_ids.csv',
        'signal_consecutive':sig_dir/'signal_shared_on_consecutive_edges.csv',
        'signal_report':sig_dir/'signal_duplicate_cost_validation.json',
        'speed_original':SPEED_BASE/f'{reg}_timeslot_edge_speed.csv',
    }
    for rd in SPEED_ROUNDS[reg]:
        p=SPEED_INCR/rd/reg
        files['speed_'+rd]=p/f'{reg}_timeslot_edge_speed_INCREMENT.csv'
        files['speed_'+rd+'_report']=p/'collection_validation.json'
        files['speed_'+rd+'_meta']=p/'round_meta.json'
    PLAN[reg]=files
PLAN['_shared']={
    'charging_poi_master':poi_dir/'amap_charging_poi_master_full.csv',
    'scenic_poi_master':poi_dir/'amap_scenic_poi_master_full.csv',
    'poi_report':poi_dir/'poi_full_detail_validation.json',
    'charging_classification':class_csv,
    'charging_report':class_report,
    'signal_summary':signal_dir/'signal_duplicate_cost_summary.json',
}

# ================ 第一阶段：按固定规则全面核对文件来源/版本/Hash ================
source_manifest=[]
file_hash={}
def register(region,role,p,sha_expected=None):
    p=require_file(p).resolve()
    digest=sha256(p)
    if sha_expected and digest.lower()!=sha_expected.lower():
        raise ValueError(f'SHA不符：{role} {region}\n文件={p}\n实际={digest}\n预期={sha_expected}')
    file_hash[str(p)]=digest
    source_manifest.append(dict(region=region,role=role,absolute_path=str(p),
                                relative_path=str(p.relative_to(BASE)) if p.is_relative_to(BASE) else '',
                                bytes=p.stat().st_size,sha256=digest))
    return digest

print('========== [1] 严格来源核对（只读取，不写原库） ==========',flush=True)
for role,p in PLAN['_shared'].items():
    expected_hash=None
    if role=='charging_poi_master':expected_hash=poi_report.get('output_files',{}).get('amap_charging_poi_master_full.csv')
    if role=='scenic_poi_master':expected_hash=poi_report.get('output_files',{}).get('amap_scenic_poi_master_full.csv')
    if role=='charging_classification':expected_hash=poi_report.get('catalogs',{}).get('charging_classified',{}).get('source_sha256')
    register('all',role,p,expected_hash)

for reg in REGIONS:
    files=PLAN[reg];e=EXPECTED[reg]
    for role,p in files.items():
        exp_hash=None
        if role=='sqlite_source':exp_hash=e['sha256']
        elif role in ('terrain_nodes','terrain_edges'):
            exp_hash=jread(files['terrain_report']).get('output_files',{}).get(p.name)
        elif role in ('charging_links_all','scenic_links_all'):
            poi_kind='charging' if role=='charging_links_all' else 'scenic'
            exp_hash=poi_report.get('output_files',{}).get(f'{reg}/amap_{poi_kind}_edge_links_full.csv')
        elif role in ('charging_links_filtered','charging_links_review'):
            exp_hash=jread(class_report).get('output_files',{}).get(p.name)
        elif role in ('signal_edges','signal_consecutive'):
            exp_hash=signal_report['regions'][reg].get('output_files_sha256',{}).get(p.name)
        elif role.startswith('speed_') and '_report' not in role and '_meta' not in role:
            if role=='speed_original':
                # 新一轮元数据记录原始CSV SHA，可交叉验证版本；原始CSV无时也由登记中的Hash确认
                pass
        register(reg,role,p,exp_hash)
    # 只读核对源库结构/计数，不复制、不修改
    db=sqlite3.connect(files['sqlite_source'].resolve().as_uri()+'?mode=ro',uri=True)
    try:
        if db.execute('SELECT COUNT(*) FROM nodes').fetchone()[0]!=e['nodes'] or db.execute('SELECT COUNT(*) FROM edges').fetchone()[0]!=e['edges']:
            raise ValueError(f'{reg} 路网行数不符')
        ne,mi,ma= db.execute('SELECT COUNT(DISTINCT edge_order),MIN(edge_order),MAX(edge_order) FROM edges').fetchone()
        if (ne,mi,ma)!=(e['edges'],0,e['edges']-1):raise ValueError(f'{reg} edge_order非全量连续')
        nodes_cols={r[1] for r in db.execute('PRAGMA table_info(nodes)')}
        edges_cols={r[1] for r in db.execute('PRAGMA table_info(edges)')}
        must_nodes={'node_id','elevation_m'}
        must_edges={'edge_order','from_node','to_node','geometry_wkt','grade_pct','elevation_gain_m',
                    'elevation_loss_m','max_gradient_pct','grade_flagged','gain_flagged'}
        if not must_nodes<=nodes_cols or not must_edges<=edges_cols:
            raise ValueError(f'{reg} 库字段缺失 nodes:{must_nodes-nodes_cols} edges:{must_edges-edges_cols}')
        if not {'signal_direction_links','meta'} <= {r[0] for r in db.execute('SELECT name FROM sqlite_master WHERE type="table"')}:
            raise ValueError(f'{reg} 信号灯表/meta缺失，版本可能不正确')
    finally: db.close()
    sig=jread(files['signal_report'])
    if sig.get('result')!='PASS' or not check_report_sources(reg,sig):raise ValueError('红绿灯核查报告不匹配：'+reg)
    # 确认补采资料的行编号基线未发生变化。报告里的新增只相对原始速度，不可相加。
    oldhash=file_hash[str(files['speed_original'].resolve())]
    for rd in SPEED_ROUNDS[reg]:
        rep=jread(files['speed_'+rd+'_report']);meta=jread(files['speed_'+rd+'_meta'])
        if rep.get('region')!=reg or rep.get('source_sqlite_sha256')!=e['sha256'] or meta.get('source_sqlite_sha256')!=e['sha256']:
            raise ValueError(f'{reg}/{rd} 补采路网版本不同，禁止整合')
        # 部分后期批次采用history_sources记录原始速度，不再设置source_speed_sha256。
        # 有可比的SHA时严格核对；没有记录不冒充已经校验，而是保持完整源文件清单与输出SHA。
        reported_base=meta.get('source_speed_sha256')
        if reported_base and reported_base.lower()!=oldhash.lower():
            raise ValueError(f'{reg}/{rd} 元数据中原速度基线SHA不同，禁止整合')
        base_entries=[x for x in meta.get('history_sources',[]) if
            isinstance(x,dict) and (x.get('path') or x.get('file') or '').replace('\\','/').endswith(f'{reg}_timeslot_edge_speed.csv')]
        for x in base_entries:
            reported=x.get('sha256') or x.get('source_sha256')
            if reported and reported.lower()!=oldhash.lower():
                raise ValueError(f'{reg}/{rd} 历史来源中的原速度CSV SHA不一致')
    print(f'[PASS] {reg}: nodes={e["nodes"]:,}, edges={e["edges"]:,}, '
          f'高程={jread(files["terrain_report"])["result"]}, 补采批次={len(SPEED_ROUNDS[reg])}',flush=True)

# 对每个输入的CSV做最基本的必要字段检查，不再通过同名模糊搜索选择文件。
for reg in REGIONS:
    f=PLAN[reg]
    kinds=[('terrain_nodes',('node_id','elevation_m','quality_status')),
           ('terrain_edges',('edge_order','grade_pct','elevation_gain_m','elevation_loss_m','sampling_status')),
           ('charging_links_all',('poi_id','edge_order','distance_m')),
           ('scenic_links_all',('poi_id','edge_order','distance_m')),
           ('charging_links_filtered',('poi_id','edge_order','distance_m')),
           ('charging_links_review',('poi_id','edge_order','distance_m')),
           ('signal_edges',('edge_order','signal_ids_json','signal_count')),
           ('signal_consecutive',('prev_edge_order','next_edge_order','shared_signal_ids_json')),
           ('speed_original',REQUIRED_SPEED)]
    for rd in SPEED_ROUNDS[reg]:kinds.append(('speed_'+rd,REQUIRED_SPEED))
    for role,cols in kinds:
        # 仅读取表头，完整逐行质量检查在merge阶段完成。
        with f[role].open('r',encoding='utf-8-sig',newline='') as fp: header=next(csv.reader(fp),[])
        if not set(cols)<=set(header):raise ValueError(f'{reg}/{role}缺少字段：{set(cols)-set(header)}')
for key,cols in [('charging_poi_master',('amap_id','name','route_car_candidate','facility_class')),
                 ('scenic_poi_master',('amap_id','name'))]:
    with PLAN['_shared'][key].open('r',encoding='utf-8-sig',newline='') as fp: header=next(csv.reader(fp),[])
    if not set(cols)<=set(header):raise ValueError('共享POI主表缺字段：'+key)

OUT.mkdir(parents=True,exist_ok=False)
with (OUT/'输入数据来源核对.csv').open('w',encoding='utf-8-sig',newline='') as fp:
    writer=csv.DictWriter(fp,fieldnames=['region','role','absolute_path','relative_path','bytes','sha256'])
    writer.writeheader();writer.writerows(source_manifest)
(OUT/'输入数据来源核对.json').write_text(json.dumps(dict(mode=MODE,base=str(BASE),
    chosen_poi_run=str(poi_dir),chosen_charging_classification_run=str(class_dir),
    chosen_signal_run=str(signal_dir),inputs=source_manifest),ensure_ascii=False,indent=2),encoding='utf-8')
print('\n========== [2] 实际将读取的位置（请人工核对） ==========',flush=True)
print('路网根目录:',BASE)
for r in ('_shared',*REGIONS):
    print('\n###',r)
    for role,p in PLAN[r].items(): print(f'  {role:27s} => {p}')
print('\n【输入清单CSV】',OUT/'输入数据来源核对.csv')
if MODE=='audit':
    print('\nAUDIT PASS：以上所有文件及版本可找到，原SQLite未修改。')
    print('请核对上方每一条来源路径；确认无误后，将 MODE 改为 merge 重跑同一Cell。')
else:
    print('\n========== [3] 开始生成三地独立新SQLite ==========',flush=True)
    BATCH=6000
    def batches(iterable,limit=BATCH):
        b=[]
        for item in iterable:
            b.append(item)
            if len(b)==limit:yield b;b=[]
        if b:yield b

    def create_schema(c):
        c.executescript('''
        CREATE TABLE IF NOT EXISTS a1_source_manifest(
          region TEXT,role TEXT,relative_path TEXT,source_sha256 TEXT,source_bytes INTEGER,
          PRIMARY KEY(region,role));
        CREATE TABLE IF NOT EXISTS a1_elevation_edge_quality(
          edge_order INTEGER PRIMARY KEY,elevation_start_m REAL,elevation_end_m REAL,grade_pct REAL,
          elevation_gain_m REAL,elevation_loss_m REAL,max_gradient_pct REAL,grade_flagged INTEGER,
          gain_flagged INTEGER,sample_count INTEGER,geometry_length_m REAL,
          sampling_status TEXT,quality_flags TEXT);
        CREATE TABLE IF NOT EXISTS a1_poi_charging(
          amap_id TEXT PRIMARY KEY,name TEXT,facility_class TEXT,access_status TEXT,
          route_car_candidate INTEGER,lon_wgs84 REAL,lat_wgs84 REAL,details_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS a1_poi_scenic(
          amap_id TEXT PRIMARY KEY,name TEXT,lon_wgs84 REAL,lat_wgs84 REAL,details_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS a1_poi_edge_links(
          poi_kind TEXT NOT NULL,poi_id TEXT NOT NULL,edge_order INTEGER NOT NULL,distance_m REAL,
          is_filtered_car_charging INTEGER NOT NULL DEFAULT 0,details_json TEXT NOT NULL,
          PRIMARY KEY(poi_kind,poi_id,edge_order));
        CREATE INDEX IF NOT EXISTS idx_a1_poi_edge_links_road ON a1_poi_edge_links(edge_order,poi_kind);
        CREATE TABLE IF NOT EXISTS a1_poi_charging_review_links(
          poi_id TEXT,edge_order INTEGER,distance_m REAL,details_json TEXT NOT NULL,
          PRIMARY KEY(poi_id,edge_order));
        CREATE TABLE IF NOT EXISTS a1_edge_signal_effective(
          edge_order INTEGER PRIMARY KEY,signal_ids_json TEXT NOT NULL,signal_count INTEGER NOT NULL,
          legacy_wait_s REAL NOT NULL,from_node TEXT,to_node TEXT);
        CREATE TABLE IF NOT EXISTS a1_signal_consecutive_overlap(
          prev_edge_order INTEGER,next_edge_order INTEGER,shared_signal_ids_json TEXT NOT NULL,
          shared_signal_count INTEGER,is_immediate_uturn INTEGER,details_json TEXT NOT NULL,
          PRIMARY KEY(prev_edge_order,next_edge_order));
        CREATE TABLE IF NOT EXISTS a1_speed_observations(
          observation_id INTEGER PRIMARY KEY,source_role TEXT NOT NULL,source_row INTEGER NOT NULL,
          edge_order INTEGER NOT NULL,slot_label TEXT NOT NULL,taken_at_raw TEXT NOT NULL,
          observed_at_unix INTEGER NOT NULL,observed_at_iso TEXT NOT NULL,
          speed_kmh REAL NOT NULL,speed_p90_kmh_raw REAL,sample_pts INTEGER NOT NULL,
          traffic_status TEXT,source TEXT,round_tag TEXT,quality_status TEXT NOT NULL,
          UNIQUE(source_role,source_row));
        CREATE INDEX IF NOT EXISTS idx_a1_speed_edge_slot_time
          ON a1_speed_observations(edge_order,slot_label,observed_at_unix);
        CREATE TABLE IF NOT EXISTS a1_speed_snapshots(
          edge_order INTEGER NOT NULL,slot_label TEXT NOT NULL,observed_at_unix INTEGER NOT NULL,
          observed_at_iso TEXT NOT NULL,accepted_speed_kmh REAL,qualified_observation_count INTEGER,
          all_observation_count INTEGER,spread_kmh REAL,quality_status TEXT NOT NULL,
          PRIMARY KEY(edge_order,slot_label,observed_at_unix));
        CREATE TABLE IF NOT EXISTS a1_speed_edge_slot_selected(
          edge_order INTEGER NOT NULL,slot_label TEXT NOT NULL,observed_at_unix INTEGER NOT NULL,
          observed_at_iso TEXT NOT NULL,speed_kmh REAL NOT NULL,qualified_observation_count INTEGER,
          quality_status TEXT NOT NULL,PRIMARY KEY(edge_order,slot_label));
        CREATE TABLE IF NOT EXISTS a1_merge_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        ''')

    def import_elevation(c,reg,files):
        exp=EXPECTED[reg];c.execute('DELETE FROM a1_elevation_edge_quality')
        # 逐条全量检查，边/节点ID完整覆盖；旧库只在目标副本中更新，不改拓扑。
        nodes_seen=0;nodes_updated=0;node_ids=set()
        def node_rows():
            nonlocal nodes_seen
            for ln,row in csv_iter(files['terrain_nodes'],('node_id','elevation_m','quality_status')):
                nid=row['node_id'].strip()
                if not nid or nid in node_ids:raise ValueError(f'{reg} 节点高程ID重复/缺失：{nid}')
                node_ids.add(nid);nodes_seen+=1
                h=row['elevation_m'].strip()
                yield (float(h) if h else None,nid)
        for batch in batches(node_rows()):
            cur=c.executemany('UPDATE nodes SET elevation_m=? WHERE node_id=?',batch)
            nodes_updated+=cur.rowcount
        if nodes_seen!=exp['nodes'] or nodes_updated!=exp['nodes']:
            raise ValueError(f'{reg} 高程节点数量/关联不匹配：源{nodes_seen},成功更新{nodes_updated},预期{exp["nodes"]}')
        if c.execute('SELECT COUNT(*) FROM nodes WHERE node_id IN (SELECT node_id FROM nodes WHERE elevation_m IS NULL)').fetchone()[0]:
            raise ValueError(f'{reg} 高程节点有空值')
        # 用stage表保存全量地形质量字段，同时更新edges现有数值列。
        edge_seen=0
        qc=[]
        def edge_rows():
            nonlocal edge_seen
            for ln,r in csv_iter(files['terrain_edges'],('edge_order','elevation_start_m','elevation_end_m','grade_pct',
                    'elevation_gain_m','elevation_loss_m','max_gradient_pct','grade_flagged','gain_flagged',
                    'sample_count','geometry_length_m','sampling_status','quality_flags')):
                eid=strict_number(r['edge_order'],int,f'{reg}高程边编号')
                if eid!=edge_seen:raise ValueError(f'{reg} 高程必须按0连续排列：期望{edge_seen}，实际{eid}，CSV行{ln}')
                edge_seen+=1
                def fl(key):
                    v=r[key].strip();return strict_number(v,float,key) if v else None
                def iv(key):
                    v=r[key].strip();return strict_number(v,int,key) if v else None
                yield (eid,fl('elevation_start_m'),fl('elevation_end_m'),fl('grade_pct'),
                       fl('elevation_gain_m'),fl('elevation_loss_m'),fl('max_gradient_pct'),
                       iv('grade_flagged'),iv('gain_flagged'),iv('sample_count'),
                       fl('geometry_length_m'),r['sampling_status'].strip(),r['quality_flags'].strip())
        for batch in batches(edge_rows()):
            c.executemany('''INSERT INTO a1_elevation_edge_quality VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',batch)
            c.executemany('''UPDATE edges SET elevation_start_m=?,elevation_end_m=?,grade_pct=?,
                elevation_gain_m=?,elevation_loss_m=?,max_gradient_pct=?,grade_flagged=?,gain_flagged=?
                WHERE edge_order=?''',[(r[1],r[2],r[3],r[4],r[5],r[6],r[7],r[8],r[0]) for r in batch])
        if edge_seen!=exp['edges']:raise ValueError(f'{reg} 地形边数量不足 {edge_seen}')
        if reg=='guangdong':
            status=c.execute("SELECT COUNT(*) FROM a1_elevation_edge_quality WHERE sampling_status='degenerate_geometry'").fetchone()[0]
            if status!=1:raise ValueError('广东退化几何应有1条，实际'+str(status))
        print(f'  DEM: 节点{nodes_seen:,}条、地形边{edge_seen:,}条',flush=True)
        return nodes_seen,edge_seen

    def import_poi(c,reg,files):
        # 只从已验收POI主表导入，保存所有原始列为JSON以免漏失明细。
        for typ,role,table in [('charging','charging_poi_master','a1_poi_charging'),
                               ('scenic','scenic_poi_master','a1_poi_scenic')]:
            count=0
            def rows():
                nonlocal count
                for ln,r in csv_iter(PLAN['_shared'][role],('amap_id','name')):
                    pid=r['amap_id'].strip()
                    if not pid:raise ValueError(f'{typ}主表第{ln}行无ID')
                    def fnum(key):
                        z=(r.get(key) or '').strip();return strict_number(z,float,key) if z else None
                    count+=1
                    js=json.dumps(r,ensure_ascii=False,separators=(',',':'))
                    if typ=='charging':
                        yield (pid,r['name'],r.get('facility_class',''),r.get('access_status',''),
                               int(r.get('route_car_candidate','0') or 0),fnum('lon_wgs84'),fnum('lat_wgs84'),js)
                    else:yield (pid,r['name'],fnum('lon_wgs84'),fnum('lat_wgs84'),js)
            placeholders='?,?,?,?,?,?,?,?' if typ=='charging' else '?,?,?,?,?'
            for batch in batches(rows()): c.executemany(f'INSERT INTO {table} VALUES ({placeholders})',batch)
            expected_count=poi_report.get('catalogs',{}).get('charging_raw' if typ=='charging' else 'scenic',{}).get('unique_pois')
            if expected_count is not None and count!=expected_count:
                raise ValueError(f'{reg}/{typ}主表数量与POI验收报告不符：{count}/{expected_count}')
        for kind,role in [('charging','charging_links_all'),('scenic','scenic_links_all')]:
            rows_count=0
            def rows():
                nonlocal rows_count
                for ln,r in csv_iter(files[role],('poi_id','edge_order','distance_m')):
                    eid=strict_number(r['edge_order'],int,'POI关联边编号')
                    if not 0<=eid<EXPECTED[reg]['edges']:raise ValueError(f'POI关联边越界 {eid}')
                    d=strict_number(r['distance_m'],float,'POI距离')
                    if d<0 or d>(60.10 if kind=='charging' else 80.10):raise ValueError('POI关联距离超出当前规则')
                    rows_count+=1
                    yield (kind,r['poi_id'].strip(),eid,d,0,json.dumps(r,ensure_ascii=False,separators=(',',':')))
            for batch in batches(rows()):
                c.executemany('INSERT INTO a1_poi_edge_links VALUES (?,?,?,?,?,?)',batch)
            expected_count=poi_report.get('regions',{}).get(reg,{}).get(kind,{}).get('valid_link_rows')
            if expected_count is not None and rows_count!=expected_count:
                raise ValueError(f'{reg}/{kind}关联数与验收报告不符 {rows_count}/{expected_count}')
        # 以分类批次的最终筛选结果标记有效汽车充电关联，不拿原始候选冒充实际可用站点。
        selected=0
        for ln,r in csv_iter(files['charging_links_filtered'],('poi_id','edge_order','distance_m')):
            cur=c.execute('''UPDATE a1_poi_edge_links SET is_filtered_car_charging=1
                WHERE poi_kind='charging' AND poi_id=? AND edge_order=? AND is_filtered_car_charging=0''',
                (r['poi_id'].strip(),strict_number(r['edge_order'],int,'过滤充电边编号')))
            if cur.rowcount!=1:raise ValueError(f'{reg} 筛选关联无法一对一匹配POI全量关联：第{ln}行')
            selected+=1
        select_expect=jread(class_report).get('regions',{}).get(reg,{}).get('selected_car_charging_link_rows')
        if selected!=select_expect:raise ValueError(f'{reg}有效充电关联数不符：{selected}/{select_expect}')
        review_cnt=0
        def review_rows():
            nonlocal review_cnt
            for ln,r in csv_iter(files['charging_links_review'],('poi_id','edge_order','distance_m')):
                review_cnt+=1
                yield (r['poi_id'].strip(),int(r['edge_order']),float(r['distance_m']),
                       json.dumps(r,ensure_ascii=False,separators=(',',':')))
        for batch in batches(review_rows()):c.executemany('INSERT INTO a1_poi_charging_review_links VALUES (?,?,?,?)',batch)
        print(f'  高德POI: 充电/景点主表及原始关联入库；有效汽车充电边关联{selected:,}, 待复核{review_cnt:,}',flush=True)
        return selected,review_cnt

    def import_signals(c,reg,files):
        effective=0;link_events=0
        def effective_rows():
            nonlocal effective,link_events
            for ln,r in csv_iter(files['signal_edges'],('edge_order','signal_ids_json','signal_count','legacy_wait_s')):
                eid=int(r['edge_order']); ids=json.loads(r['signal_ids_json']); count=int(r['signal_count'])
                if not (isinstance(ids,list) and len(ids)==len(set(ids))==count and count>0):
                    raise ValueError(f'{reg} 有效红绿灯ID无效 {eid}')
                if not 0<=eid<EXPECTED[reg]['edges']:raise ValueError('有效红绿灯边越界')
                wait=float(r['legacy_wait_s'])
                if abs(wait-30.0*count)>0.001:raise ValueError('信号灯模拟等候时间不一致')
                effective+=1;link_events+=count
                yield(eid,json.dumps(ids,ensure_ascii=False),count,wait,r.get('from_node',''),r.get('to_node',''))
        for batch in batches(effective_rows()):c.executemany('INSERT INTO a1_edge_signal_effective VALUES (?,?,?,?,?,?)',batch)
        expect=jread(files['signal_report'])
        if effective!=expect.get('edges_with_effective_signals') or link_events!=expect.get('effective_edge_signal_link_rows'):
            raise ValueError(f'{reg} 红绿灯有效关联不符')
        overlaps=0
        def overlap_rows():
            nonlocal overlaps
            for ln,r in csv_iter(files['signal_consecutive'],('prev_edge_order','next_edge_order',
                                                    'shared_signal_ids_json','shared_signal_count','is_immediate_uturn')):
                a=int(r['prev_edge_order']);b=int(r['next_edge_order'])
                if not (0<=a<EXPECTED[reg]['edges'] and 0<=b<EXPECTED[reg]['edges']):raise ValueError('红绿灯相邻边越界')
                ids=json.loads(r['shared_signal_ids_json']);cnt=int(r['shared_signal_count'])
                if len(ids)!=cnt:raise ValueError('信号灯共享ID计数不一致')
                overlaps+=1
                yield(a,b,json.dumps(ids,ensure_ascii=False),cnt,int(r['is_immediate_uturn']),
                      json.dumps(r,ensure_ascii=False,separators=(',',':')))
        for batch in batches(overlap_rows()):c.executemany('INSERT INTO a1_signal_consecutive_overlap VALUES (?,?,?,?,?,?)',batch)
        print(f'  红绿灯: 有效带灯边{effective:,}, 相邻边重叠候选{overlaps:,}（掉头候选单独保留）',flush=True)
        return effective,overlaps

    def import_speed(c,reg,files):
        sources=[('speed_original',files['speed_original'])]+[(f'speed_{rd}',files[f'speed_{rd}']) for rd in SPEED_ROUNDS[reg]]
        all_rows=0;good_rows=0;by_file={}
        for source_role,p in sources:
            cnt=0
            def rows():
                nonlocal cnt,all_rows,good_rows
                for ln,r in csv_iter(p,REQUIRED_SPEED):
                    eid=strict_number(r['edge_order'],int,'速度边ID')
                    if not 0<=eid<EXPECTED[reg]['edges']:raise ValueError(f'{p} 第{ln}行边越界')
                    speed=strict_number(r['speed_kmh'],float,'速度')
                    speed2=strict_number(r['speed_p90_kmh'],float,'speed_p90_kmh原字段')
                    pts=strict_number(r['sample_pts'],int,'样本命中点数')
                    if pts<0:raise ValueError(f'{p} 第{ln}行负样本数')
                    slot=r['slot_label'].strip()
                    if not slot:raise ValueError(f'{p} 第{ln}行时段空白')
                    stamp,iso=normalize_time(r['taken_at'])
                    if source_role!='speed_original' and r['round_tag'].strip()!=source_role[len('speed_'):]:
                        raise ValueError(f'{p} 第{ln}行轮次标签错位：{r["round_tag"]}')
                    good=int(pts>=MIN_SAMPLE_PTS and MIN_VALID_SPEED_KMH<speed<=MAX_VALID_SPEED_KMH)
                    quality=('qualified' if good else 'insufficient_samples' if pts<MIN_SAMPLE_PTS else 'invalid_speed')
                    cnt+=1;all_rows+=1;good_rows+=good
                    yield(source_role,ln,eid,slot,r['taken_at'].strip(),stamp,iso,speed,speed2,pts,
                          r['traffic_status'].strip(),r['source'].strip(),r['round_tag'].strip(),quality)
            for batch in batches(rows()):c.executemany('''INSERT INTO a1_speed_observations
                (source_role,source_row,edge_order,slot_label,taken_at_raw,observed_at_unix,observed_at_iso,
                 speed_kmh,speed_p90_kmh_raw,sample_pts,traffic_status,source,round_tag,quality_status)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',batch)
            by_file[source_role]=cnt
            print(f'  速度源 {source_role}: {cnt:,}行',flush=True)
        # 每个时点按同一有向边、同一时段跨来源聚合：大于10km/h冲突不选；弱样本不选。
        sql='''SELECT edge_order,slot_label,observed_at_unix,observed_at_iso,speed_kmh,quality_status
               FROM a1_speed_observations ORDER BY edge_order,slot_label,observed_at_unix,observation_id'''
        current=None;values=[];all_count=0;iso='';snapshot_cnt=0;conflicts=0
        def flush():
            nonlocal snapshot_cnt,conflicts
            if current is None:return None
            spread=max(values)-min(values) if values else None
            if not values:stat='no_qualified_observation';selected=None
            elif spread>CONFLICT_THRESHOLD_KMH:stat='qualified_sources_disagree';selected=None;conflicts+=1
            else:stat='accepted';selected=float(statistics.median(values))
            snapshot_cnt+=1
            return (current[0],current[1],current[2],iso,selected,len(values),all_count,spread,stat)
        pending=[]
        for e,slot,t,dt,v,status in c.execute(sql):
            key=(e,slot,t)
            if key!=current:
                rec=flush()
                if rec:pending.append(rec)
                if len(pending)>=BATCH:
                    c.executemany('INSERT INTO a1_speed_snapshots VALUES (?,?,?,?,?,?,?,?,?)',pending);pending=[]
                current=key;values=[];all_count=0;iso=dt
            all_count+=1
            if status=='qualified':values.append(v)
        rec=flush()
        if rec:pending.append(rec)
        if pending:c.executemany('INSERT INTO a1_speed_snapshots VALUES (?,?,?,?,?,?,?,?,?)',pending)
        # 从全部无冲突合格快照中选每条边/每个时段最新的一次，既保留历史，又输出算法可用的代表值。
        c.execute('''INSERT INTO a1_speed_edge_slot_selected
          SELECT s.edge_order,s.slot_label,s.observed_at_unix,s.observed_at_iso,s.accepted_speed_kmh,
                 s.qualified_observation_count,s.quality_status
          FROM a1_speed_snapshots s
          WHERE s.quality_status='accepted' AND NOT EXISTS (
             SELECT 1 FROM a1_speed_snapshots t
             WHERE t.edge_order=s.edge_order AND t.slot_label=s.slot_label
               AND t.quality_status='accepted' AND t.observed_at_unix>s.observed_at_unix)''')
        raw_cover=c.execute("SELECT COUNT(DISTINCT edge_order) FROM a1_speed_observations WHERE quality_status='qualified'").fetchone()[0]
        selected_cover=c.execute('SELECT COUNT(DISTINCT edge_order) FROM a1_speed_edge_slot_selected').fetchone()[0]
        print(f'  速度: 全部{all_rows:,}行、合格{good_rows:,}行；快照{snapshot_cnt:,}组，冲突{conflicts:,}组',flush=True)
        print(f'  合格原始覆盖{raw_cover:,}/{EXPECTED[reg]["edges"]:,}={raw_cover/EXPECTED[reg]["edges"]:.2%}；'
              f'无冲突代表值覆盖{selected_cover:,}/{EXPECTED[reg]["edges"]:,}={selected_cover/EXPECTED[reg]["edges"]:.2%}',flush=True)
        if reg=='shenzhen' and raw_cover!=EXPECTED_SHENZHEN_ALL_QUALIFIED_EDGES:
            raise ValueError(f'深圳九轮合格边校验失败：{raw_cover:,} != {EXPECTED_SHENZHEN_ALL_QUALIFIED_EDGES:,}。'
                             '可能漏读某一轮、路网版本不一致或轮次数据有变化；请核对，不允许默默放行。')
        slot_stats={}
        for slot,raw,selected in c.execute('''SELECT a.slot_label,
          (SELECT COUNT(DISTINCT edge_order) FROM a1_speed_observations WHERE quality_status='qualified' AND slot_label=a.slot_label),
          (SELECT COUNT(*) FROM a1_speed_edge_slot_selected WHERE slot_label=a.slot_label)
          FROM (SELECT DISTINCT slot_label FROM a1_speed_observations) a ORDER BY a.slot_label'''):
            slot_stats[slot]={'qualified_edges':raw,'selected_edges':selected}
        unknown=[slot for slot in slot_stats if slot not in ('morning','noon','evening','evening_late','night')]
        if unknown: print('  [提醒] 原始时段标签不自动重映射:',unknown,flush=True)
        return {'input_rows':all_rows,'qualified_rows':good_rows,'snapshot_groups':snapshot_cnt,
                'conflict_groups':conflicts,'raw_qualified_edge_coverage':raw_cover,
                'selected_edge_coverage':selected_cover,'by_file':by_file,
                'by_original_slot':slot_stats,'unmapped_original_slots':unknown}

    results={};temp_files=[]
    try:
        for reg in REGIONS:
            print(f'\n======== {reg} 开始独立合并 ========',flush=True)
            files=PLAN[reg];original=files['sqlite_source'];dest=OUT/f'{reg}_merged.sqlite'
            part=OUT/f'.{reg}_merged.building.sqlite'
            if part.exists() or dest.exists():raise FileExistsError('拒绝覆盖：'+str(part if part.exists() else dest))
            free=shutil.disk_usage(OUT).free
            if free<original.stat().st_size*2+150*1024*1024:
                raise OSError(f'{reg}: 磁盘空间不足。需至少 {original.stat().st_size*2/1024**3:.2f}GiB+余量')
            shutil.copy2(original,part);temp_files.append(part)
            c=sqlite3.connect(part)
            try:
                c.execute('PRAGMA journal_mode=MEMORY')  # 仅对未发布的副本写入，失败删除；源库只读
                c.execute('PRAGMA synchronous=NORMAL')
                c.execute('PRAGMA temp_store=FILE')
                c.execute('PRAGMA cache_size=-120000')
                create_schema(c)
                c.execute('BEGIN IMMEDIATE')
                for x in source_manifest:
                    if x['region'] in ('all',reg):
                        c.execute('INSERT INTO a1_source_manifest VALUES (?,?,?,?,?)',
                                  (x['region'],x['role'],x['relative_path'],x['sha256'],x['bytes']))
                a,b=import_elevation(c,reg,files)
                charging,review=import_poi(c,reg,files)
                sig,overlap=import_signals(c,reg,files)
                sp=import_speed(c,reg,files)
                data={
                    'merged_at':datetime.now(CN_TZ).isoformat(timespec='seconds'),
                    'region':reg,'source_sqlite_sha256':EXPECTED[reg]['sha256'],
                    'road_nodes':a,'road_edges':b,'selected_car_charging_links':charging,
                    'charging_review_links':review,'signal_edges':sig,'signal_overlap_pairs':overlap,
                    'speed':sp,'method':'new_sqlite_copy; source sqlite unchanged; EDGE_ID stable',
                    'speed_integration_version':'shenzhen original + rounds 01-09; nanshan original + rounds 01-02; guangdong original',
                    'speed_qualification':'每条独立记录sample_pts>=5, 0<speed_kmh<=130；跨批次不拼sample_pts；按原始slot_label独立统计。',
                    'speed_source_note':'高德导航预计路程/耗时推算的道路速度，不是车载GPS实测；sample_pts是折线命中点数；speed_p90_kmh为历史字段名但不是P90',
                    'slot_note':'morning_late/morning_late2为原始时段标签；不强行映射到morning；算法用具体slot_label查询，缺失时回退基础speed_kph。',
                    'fallback_note':'无合格速度的有向边使用edges.speed_kph等原基础估算速度，不伪造观测',
                    'signal_cost_note':'每灯30秒模拟；仅连续相邻边的同一信号灯ID不重复计费；A2须实现路径级规则，入库不会自动修改算法',
                    'elevation_note':'广东退化几何保留缺失与quality_flag，不伪造坡度',
                    'poi_note':'汽车充电只是规则筛选候选，不表示站点真实开放可用',
                }
                for k,v in data.items():
                    c.execute('INSERT INTO a1_merge_meta VALUES (?,?)',
                              (k,json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else str(v)))
                c.commit()
                # 重要：一定在提交并关闭前全库校验；输入与输出路网节点/边数量相同。
                integrity=c.execute('PRAGMA integrity_check').fetchone()[0]
                if integrity!='ok':raise RuntimeError(f'{reg} 完整性检查失败 {integrity}')
                nn=c.execute('SELECT COUNT(*) FROM nodes').fetchone()[0]
                ne=c.execute('SELECT COUNT(*) FROM edges').fetchone()[0]
                en=c.execute('SELECT COUNT(*) FROM a1_elevation_edge_quality').fetchone()[0]
                if (nn,ne,en)!=(EXPECTED[reg]['nodes'],EXPECTED[reg]['edges'],EXPECTED[reg]['edges']):
                    raise RuntimeError(f'{reg} 完整性计数不符: {nn}/{ne}/{en}')
                # 关键的跨表关系检测（POI标签与边编号）；抽全量而非抽样。
                broken=c.execute('''SELECT COUNT(*) FROM a1_poi_edge_links x
                   LEFT JOIN edges e ON x.edge_order=e.edge_order WHERE e.edge_order IS NULL''').fetchone()[0]
                missingpoicharge=c.execute('''SELECT COUNT(*) FROM a1_poi_edge_links x
                    LEFT JOIN a1_poi_charging p ON p.amap_id=x.poi_id
                    WHERE x.poi_kind='charging' AND p.amap_id IS NULL''').fetchone()[0]
                missingpoiscenic=c.execute('''SELECT COUNT(*) FROM a1_poi_edge_links x
                    LEFT JOIN a1_poi_scenic p ON p.amap_id=x.poi_id
                    WHERE x.poi_kind='scenic' AND p.amap_id IS NULL''').fetchone()[0]
                if broken or missingpoicharge or missingpoiscenic:
                    raise RuntimeError(f'{reg} POI关联错误：边{broken} 充电{missingpoicharge} 景点{missingpoiscenic}')
                data['sqlite_integrity_check']=integrity
                data['orphan_poi_edge_links']=broken
            finally:c.close()
            os.replace(part,dest);temp_files.remove(part)
            data['output_sqlite']=str(dest)
            data['output_sqlite_sha256']=sha256(dest)
            data['result']='PASS'
            results[reg]=data
            print(f'[{reg}] 完成，新库：{dest}\nSHA256: {data["output_sqlite_sha256"]}',flush=True)
        # 输出汇总：按固定的原始标签列示，不把unknown两种标签误写成morning。
        covrows=[]
        for region,item in results.items():
            edge_total=EXPECTED[region]['edges']
            slots=item['speed']['by_original_slot']
            for slot in ('all',*RAW_TIME_SLOTS):
                if slot=='all':
                    qualified=item['speed']['raw_qualified_edge_coverage']
                    selected=item['speed']['selected_edge_coverage']
                else:
                    qualified=slots.get(slot,{}).get('qualified_edges',0)
                    selected=slots.get(slot,{}).get('selected_edges',0)
                covrows.append({'region':region,'slot_label':slot,'road_edge_total':edge_total,
                                'qualified_edge_count':qualified,
                                'qualified_edge_coverage_pct':round(100*qualified/edge_total,5),
                                'selected_edge_count':selected,
                                'selected_edge_coverage_pct':round(100*selected/edge_total,5)})
        with (OUT/'三地区合格道路及代表速度覆盖率.csv').open('w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=list(covrows[0]));w.writeheader();w.writerows(covrows)
        report={'run_id':RUN_ID,'result':'PASS','source_sqlite_untouched':True,
                'inputs_manifest':str(OUT/'输入数据来源核对.csv'),
                'coverage_summary':str(OUT/'三地区合格道路及代表速度覆盖率.csv'),
                'regions':results}
        (OUT/'最终SQLite整合验收.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print('\n========== 三地独立SQLite整合PASS ==========',flush=True)
        print('验收报告：',OUT/'最终SQLite整合验收.json')
    except BaseException:
        # 只删除未完成的building临时库；已经完成的独立区域版本不覆盖、保留现场。
        for part in temp_files:
            try:part.unlink(missing_ok=True)
            except Exception:pass
        failure={'run_id':RUN_ID,'result':'FAILED','finished_regions':list(results),
                 'error':traceback.format_exc(limit=8),
                 'note':'原始sqlite完全保留；未成功发布的临时库已清理'}
        (OUT/'整合失败诊断.json').write_text(json.dumps(failure,ensure_ascii=False,indent=2),encoding='utf-8')
        raise