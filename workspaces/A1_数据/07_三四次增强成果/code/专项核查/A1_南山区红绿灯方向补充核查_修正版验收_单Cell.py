#[AI]
# 第三次作业A1：南山区v3_signal_direction版本补充核查。
# 目的：修复“未关联红绿灯=0”的统计报告错误；全量复核全部信号灯/关联/27,893条边；
#       检查只有反向关联的4个红绿灯附近道路及OSM Way标签，输出QGIS检查材料。
# 不重写/覆盖GraphML、任何既有CSV及报告；仅创建新质量检验目录。
from pathlib import Path
from collections import defaultdict, Counter
from datetime import datetime
import csv, hashlib, json, math, re
import xml.etree.ElementTree as ET

from shapely import wkt
from shapely.geometry import Point, mapping
from shapely.ops import transform
from shapely.strtree import STRtree
from pyproj import Transformer
import osmium

# ==== 1. 路径、固定版本与工具 ====
ROOT = next((p for p in (Path.cwd(), *Path.cwd().parents)
             if (p / 'workspaces' / 'A1_数据' / '01_路网清单').is_dir()), None)
if ROOT is None:
    raise FileNotFoundError('请在 route-plan-main 项目目录内运行本Cell')
BASE = ROOT / 'workspaces' / 'A1_数据' / '01_路网清单'
ATTR = BASE / 'attributes' / 'nanshan_v3'
D = ATTR / 'signal_direction_mapping'
OLD = BASE / 'raw' / 'nanshan_driving_a1_fixed.graphml'
PREV = BASE / 'processed' / 'nanshan_driving_a1_fixed_v3.graphml'
NEW = BASE / 'processed' / 'nanshan_driving_a1_fixed_v3_signal_direction.graphml'
LINK_FILE = D / 'nanshan_signal_direction_links.csv'
POI_FILE = D / 'nanshan_signal_direction_poi.csv'
EDGE_FILE = D / 'edge_v3_attributes.csv'
A3_FILE = D / 'edge_attributes_a3_performance_signal_direction.csv'
REPORT_FILE = D / 'nanshan_signal_direction_validation.json'
PBF = Path(r'D:\a1_osm_test\shenzhen.osm.pbf')
if not PBF.is_file():
    PBF = BASE / 'raw' / 'shenzhen.osm.pbf'

EXPECTED_HASHES = {
    'old': '71d25d66ebf36364132006b45d0db10b89925131a923032d0c09adc6ee4fec90',
    'v3': 'e3fcd61bb02265a4cd19f4ebe1f135031cb78509a0ba55066a6c9b56ca206ad6',
    'signal_direction': 'd9914e3ec912c66f336884fee240a686f0de81dcfe6aa870474d371f8b0f6dd0',
    'pbf': '2e95d363feec71abe29b48bd76d6725ad6cd295f35546381a000ee1be6488f4f',
}
for path in (OLD, PREV, NEW, LINK_FILE, POI_FILE, EDGE_FILE, A3_FILE, REPORT_FILE):
    if not path.is_file():
        raise FileNotFoundError(f'缺少原有成果：{path}')
if not PBF.is_file():
    raise FileNotFoundError('找不到原始深圳PBF；请确认 D:\\a1_osm_test\\shenzhen.osm.pbf')

def sha256(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(data)
    return h.hexdigest()

def read_csv(path):
    with path.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))

def write_csv(path, rows, columns):
    with path.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction='ignore')
        w.writeheader(); w.writerows(rows)

def verify(condition, message):
    if not condition:
        raise AssertionError(message)

print('[1/5] 核对全部文件SHA-256...', flush=True)
file_hashes = {label: sha256(p) for label, p in [('old', OLD), ('v3', PREV),
                  ('signal_direction', NEW), ('pbf', PBF)]}
for k, got in file_hashes.items():
    verify(got == EXPECTED_HASHES[k], f'{k}文件版本变化：{got}')
source_report = json.loads(REPORT_FILE.read_text(encoding='utf-8-sig'))
verify(source_report['new_graphml_sha256'] == file_hashes['signal_direction'], '原方向映射报告哈希不符')

# ==== 2. 全量复核1103个红绿灯、1405条候选关系、30秒模拟规则 ====
print('[2/5] 全量核对方向明细与每个信号灯状态...', flush=True)
poi_rows, link_rows, edge_rows, a3_rows = (read_csv(p) for p in
    (POI_FILE, LINK_FILE, EDGE_FILE, A3_FILE))
verify(len(poi_rows) == 1103, 'POI总数异常')
verify(len(link_rows) == 1405, '候选关系总数异常')
verify(len(edge_rows) == len(a3_rows) == 27893, '全量边属性表数量异常')
poi_by_id = {r['signal_id']: r for r in poi_rows}
verify(len(poi_by_id) == len(poi_rows), '信号灯POI ID重复')
links_by_poi = defaultdict(list)
links_by_edge = defaultdict(list)
unique_links = set()
outcomes = Counter()
for r in link_rows:
    sid, eid, outcome = r['signal_id'], int(r['graphml_edge_order']), r['mapping_outcome']
    verify(sid in poi_by_id and 0 <= eid < 27893, f'非法关联：{sid}/{eid}')
    verify((sid, eid) not in unique_links, f'重复关联：{sid}/{eid}')
    unique_links.add((sid, eid))
    verify(outcome in {'confirmed_applies','confirmed_opposite_excluded','simulated_unknown'}, f'未知结果：{outcome}')
    verify((r['counted_in_simulated_cost'] == 'yes') == (outcome != 'confirmed_opposite_excluded'), f'候选计费标记错误：{sid}/{eid}')
    wait = float(r['assumed_wait_s'])
    verify(math.isclose(wait, 0.0 if outcome == 'confirmed_opposite_excluded' else 30.0,
                        abs_tol=1e-8), f'模拟惩罚错误：{sid}/{eid}')
    links_by_poi[sid].append(r); links_by_edge[eid].append(r); outcomes[outcome] += 1

linked_ids = set(links_by_poi)
unlinked = sorted(set(poi_by_id) - linked_ids)
verify(len(unlinked) == 7, f'原本未关联红绿灯的数量异常：{len(unlinked)}')
case_ids = []
for r in poi_rows:
    sid = r['signal_id']; ls = links_by_poi.get(sid, [])
    if not ls:
        verify(r['direction_mapping_status'] == 'unlinked', f'未关联标签错误：{sid}')
        continue
    n_applies = sum(z['mapping_outcome'] == 'confirmed_applies' for z in ls)
    n_sim = sum(z['mapping_outcome'] == 'simulated_unknown' for z in ls)
    n_opp = sum(z['mapping_outcome'] == 'confirmed_opposite_excluded' for z in ls)
    verify(int(r['direction_mapping_confirmed_edges']) == n_applies and
           int(r['direction_mapping_simulated_edges']) == n_sim and
           int(r['direction_mapping_opposite_excluded_edges']) == n_opp,
           f'主表方向分类统计不一致：{sid}')
    verify(int(r['matched_edge_count']) == len(ls), f'原关联数量不一致：{sid}')
    if n_opp and not (n_applies or n_sim):
        case_ids.append(sid)
verify(len(case_ids) == 4, f'仅反向关联的信号灯数量异常：{len(case_ids)}')

# ==== 3. 全量核对方向更新版GraphML全部27,893条边，及A3属性表 ====
print('[3/5] 全量核查27,893条边的方向、计数、30秒兜底及非红绿灯属性...', flush=True)
V3_FIELDS = [
    'v3_base_travel_time_s_est', 'v3_signal_count_candidate',
    'v3_signal_wait_s_candidate_est', 'v3_signal_ids_json', 'v3_signal_direction_status',
    'v3_scenic_unique_count_candidate', 'v3_scenic_core_count_candidate',
    'v3_scenic_extra_count_candidate', 'v3_scenic_poi_ids_json',
    'v3_car_charging_count_candidate', 'v3_car_charging_poi_ids_json',
]
SIGNAL_FIELDS = {
    'v3_signal_count_candidate', 'v3_signal_wait_s_candidate_est',
    'v3_signal_ids_json', 'v3_signal_direction_status',
}
expected_columns = {'graphml_edge_order','graphml_xml_edge_id','from_node','to_node'} | set(V3_FIELDS)
verify(expected_columns <= set(edge_rows[0]), '全量边表缺列')
expected_status = Counter()

# 全量恢复旧GraphML哈希，确保旧节点、边、原属性全部不变。
restore = hashlib.sha256()
restore_pattern = re.compile(rb'<data key="v3_[a-z0-9_]+">[^<]*</data>')
with NEW.open('rb') as f:
    removed_edges = 0; removed_keys = set()
    for line in f:
        s = line.lstrip()
        if s.startswith(b'<key id="v3_'):
            m = re.search(rb'<key id="([^"]+)"', s)
            verify(m is not None, '新增key格式异常')
            removed_keys.add(m.group(1).decode()); continue
        if s.startswith(b'<edge '):
            line, n = restore_pattern.subn(b'', line)
            verify(n == 11, f'第{removed_edges}条边新增数据项不是11项')
            removed_edges += 1
        restore.update(line)
verify(removed_edges == 27893 and removed_keys == set(V3_FIELDS), 'GraphML新增字段数异常')
verify(restore.hexdigest() == file_hashes['old'], '删除新字段后不能还原原始GraphML哈希')

with NEW.open('rb') as f:
    node_count = 0; edge_count = 0
    for line in f:
        s = line.lstrip()
        if s.startswith(b'<node '): node_count += 1
        if not s.startswith(b'<edge '): continue
        el = ET.fromstring(s.strip())
        data = {x.get('key'): (x.text or '') for x in el if x.tag.rsplit('}',1)[-1]=='data'}
        row, ar = edge_rows[edge_count], a3_rows[edge_count]
        verify((el.get('id'),el.get('source'),el.get('target')) ==
               (row['graphml_xml_edge_id'],row['from_node'],row['to_node']), f'GraphML端点/编号错误：{edge_count}')
        verify(int(row['graphml_edge_order']) == int(ar['graphml_edge_order']) == edge_count,
               f'CSV边序号错误：{edge_count}')
        verify(set(V3_FIELDS) <= set(data), f'边{edge_count}缺少v3字段')
        for field in V3_FIELDS:
            # 对JSON ID集合做真实数组比较；其余用数值或字符串比较。
            csv_value = row[field]
            graph_value = data[field]
            if field.endswith('_ids_json'):
                verify(json.loads(csv_value) == json.loads(graph_value), f'边{edge_count} JSON列表不一致：{field}')
            elif field in {'v3_base_travel_time_s_est','v3_signal_wait_s_candidate_est'}:
                verify(math.isclose(float(csv_value),float(graph_value),rel_tol=0,abs_tol=1e-5),
                       f'边{edge_count}数值不一致：{field}')
            else:
                verify(csv_value == graph_value, f'边{edge_count}文本不一致：{field}')
            # 与面向A3的完整边属性表再次对齐。
            a3_key = field.removeprefix('v3_')
            verify(a3_key in ar, f'A3表缺少列：{a3_key}')
            if field.endswith('_ids_json'):
                verify(json.loads(ar[a3_key]) == json.loads(csv_value), f'A3 JSON不一致：{edge_count}/{field}')
            elif field in {'v3_base_travel_time_s_est','v3_signal_wait_s_candidate_est'}:
                verify(math.isclose(float(ar[a3_key]),float(csv_value),abs_tol=1e-5), f'A3数值不一致：{edge_count}/{field}')
            else:
                verify(ar[a3_key] == csv_value, f'A3值不一致：{edge_count}/{field}')
        ls = links_by_edge.get(edge_count, [])
        applied = {z['signal_id'] for z in ls if z['mapping_outcome'] != 'confirmed_opposite_excluded'}
        excluded = {z['signal_id'] for z in ls if z['mapping_outcome'] == 'confirmed_opposite_excluded'}
        verify(not (applied & excluded), f'边{edge_count}同灯被计入又排除')
        verify(set(json.loads(data['v3_signal_ids_json'])) == applied, f'边{edge_count}最终计费集合不符')
        verify(int(data['v3_signal_count_candidate']) == len(applied), f'边{edge_count}信号灯数不符')
        verify(math.isclose(float(data['v3_signal_wait_s_candidate_est']), 30.0 * len(applied), abs_tol=1e-5),
               f'边{edge_count}30秒模拟等待不符')
        confirmed = any(z['mapping_outcome'] == 'confirmed_applies' for z in ls)
        simulated = any(z['mapping_outcome'] == 'simulated_unknown' for z in ls)
        status = ('mixed_osm_confirmed_and_simulated' if confirmed and simulated else
                  'osm_direction_confirmed' if confirmed else
                  'simulated_direction_unconfirmed' if simulated else
                  'osm_opposite_excluded' if excluded else 'no_signal')
        verify(data['v3_signal_direction_status'] == status, f'边{edge_count}方向状态不符')
        expected_status[status] += 1
        edge_count += 1
verify((node_count, edge_count) == (13357, 27893), '全量节点边规模不符')
verify(sum(int(r['v3_signal_count_candidate']) for r in edge_rows) == 1289, '计费关联数量不符')
verify(sum(outcomes.values()) == 1405, '方向映射未覆盖全部关联')

# ==== 4. 4例专项：20米内全部相邻有向边 + 原始PBF Way标签/节点归属 ====
print('[4/5] 检查4个仅反向候选信号灯，列出20米内全部道路并查OSM原始Way...', flush=True)
TO_UTM = Transformer.from_crs('EPSG:4326','EPSG:32650',always_xy=True).transform
projected = []
for r in a3_rows:
    geom = wkt.loads(r['geometry_wkt'])
    verify(geom.geom_type in ('LineString','MultiLineString'), '道路几何类型异常')
    projected.append(transform(TO_UTM,geom))
tree = STRtree(projected)
NEARBY_RADIUS_M = 20.0
candidate_records = []
for sid in sorted(case_ids):
    p = poi_by_id[sid]
    center = Point(float(p['lon']),float(p['lat']))
    center_m = transform(TO_UTM,center)
    original_eids = {int(x['graphml_edge_order']) for x in links_by_poi[sid]}
    for index in tree.query(center_m.buffer(NEARBY_RADIUS_M)):
        idx = int(index)
        dist = center_m.distance(projected[idx])
        if dist > NEARBY_RADIUS_M + 1e-6: continue
        row = a3_rows[idx]
        candidate_records.append({
            'signal_id':sid, 'graphml_edge_order':idx,
            'osm_way_id':str(row['osmid']), 'from_node':row['from_node'],
            'to_node':row['to_node'], 'highway':row['highway'],
            'distance_m':round(float(dist),3),
            'is_original_10m_link': 'yes' if idx in original_eids else 'no',
            'source_osm_way_traffic_signal_member':'unknown',
            'source_osm_way_oneway':'', 'source_osm_way_highway':'',
            'inspection_result':'original_confirmed_opposite' if idx in original_eids else 'nearby_only_not_direction_confirmed',
        })
candidate_records.sort(key=lambda z:(z['signal_id'],z['distance_m'],z['graphml_edge_order']))

# 从原始PBF查Way节点归属与oneway，不从空间邻近擅自推断灯控方向。
parent_ways = defaultdict(set)
way_info = {}
way_ids = {int(r['osm_way_id']) for r in candidate_records if str(r['osm_way_id']).isdigit()}
signal_nids = {int(sid.split(':')[1]) for sid in case_ids}
class WayCheck(osmium.SimpleHandler):
    def way(self, way):
        wid = int(way.id)
        if wid not in way_ids:
            return
        refs = {int(n.ref) for n in way.nodes}
        way_info[wid] = {
            'oneway':way.tags.get('oneway',''),
            'highway':way.tags.get('highway',''),
        }
        for nid in (refs & signal_nids):
            parent_ways[nid].add(wid)
WayCheck().apply_file(str(PBF))
for r in candidate_records:
    wid = int(r['osm_way_id']) if str(r['osm_way_id']).isdigit() else None
    info = way_info.get(wid, {})
    r['source_osm_way_traffic_signal_member'] = (
        'yes' if wid in parent_ways.get(int(r['signal_id'].split(':')[1]),set()) else
        'no' if info else 'source_way_missing_from_pbf'
    )
    r['source_osm_way_oneway'] = info.get('oneway','')
    r['source_osm_way_highway'] = info.get('highway','')

# 检查原始唯一候选的PBF父Way关系，若不成立，问题必须优先处理。
for sid in case_ids:
    oldrows = [r for r in candidate_records if r['signal_id'] == sid and r['is_original_10m_link']=='yes']
    verify(len(oldrows)==len(links_by_poi[sid]),f'{sid}原候选没有完整出现在近邻列表')
    for r in oldrows:
        verify(r['source_osm_way_traffic_signal_member']=='yes',
               f'原信号灯不是对应OSM Way节点，请人工重查：{sid}')

# 输出每个信号灯的一张归纳表；能看到附近其他道路，但不自动把灯转移过去。
cases = []
for sid in sorted(case_ids):
    rows = [r for r in candidate_records if r['signal_id'] == sid]
    original = [r for r in rows if r['is_original_10m_link']=='yes']
    nearby = [r for r in rows if r['is_original_10m_link']!='yes']
    p = poi_by_id[sid]
    cases.append({
        'signal_id':sid,'lon':p['lon'],'lat':p['lat'],
        'osm_direction':p['osm_direction'],
        'original_linked_edge_ids_json':json.dumps([r['graphml_edge_order'] for r in original]),
        'original_osm_way_ids_json':json.dumps([r['osm_way_id'] for r in original]),
        'original_source_way_oneway_json':json.dumps([r['source_osm_way_oneway'] for r in original]),
        'original_links_all_confirmed_opposite':'yes',
        'nearby_other_edges_within_10m':sum(r['distance_m']<=10.01 for r in nearby),
        'nearby_other_edges_within_20m':len(nearby),
        'nearby_other_edges_with_signal_node_in_osm_way':sum(r['source_osm_way_traffic_signal_member']=='yes' for r in nearby),
        'current_cost':'excluded_confirmed_opposite',
        'proposed_action':'QGIS_manual_review_only_do_not_auto_attach_to_nearby_road',
    })

# ==== 5. 输出修正报告、四例检查表和QGIS GeoJSON；不覆盖旧成果 ====
print('[5/5] 输出修正版验证报告与QGIS检查材料...', flush=True)
OUT = ATTR / 'signal_direction_review' / ('nanshan_review_'+datetime.now().strftime('%Y%m%d_%H%M%S'))
OUT.mkdir(parents=True,exist_ok=False)
write_csv(OUT/'four_opposite_only_signals.csv',cases,list(cases[0]))
write_csv(OUT/'four_signals_nearby_edges_full.csv',candidate_records,list(candidate_records[0]))
write_csv(OUT/'originally_unlinked_seven_signals.csv',
          [poi_by_id[sid] for sid in unlinked], list(poi_rows[0]))
features=[]
for r in cases:
    features.append({'type':'Feature','geometry':mapping(Point(float(r['lon']),float(r['lat']))),
                     'properties':{k:v for k,v in r.items() if k not in ('lon','lat')}})
(OUT/'four_signals_points.geojson').write_text(
    json.dumps({'type':'FeatureCollection','features':features},ensure_ascii=False),encoding='utf-8')
feature_lines=[]
for r in candidate_records:
    a3 = a3_rows[r['graphml_edge_order']]
    g = wkt.loads(a3['geometry_wkt'])
    feature_lines.append({'type':'Feature','geometry':mapping(g),'properties':r})
(OUT/'four_signals_nearby_roads.geojson').write_text(
    json.dumps({'type':'FeatureCollection','features':feature_lines},ensure_ascii=False),encoding='utf-8')

corrected = dict(source_report)
corrected.update({
    'report_revision':'v2_corrected_unlinked_count_and_4_signal_case_review',
    'supersedes_original_validation_report':str(REPORT_FILE),
    'validation_result':'PASS',
    'integrity_result':'PASS',
    'direction_mapping_completeness':'PARTIAL',
    'manual_review_required_signal_count':4,
    'manual_review_signal_ids':sorted(case_ids),
    'unlinked_signal_pois':len(unlinked),
    'previous_report_unlinked_signal_pois':source_report.get('unlinked_signal_pois'),
    'new_applied_signal_edge_links':sum(int(r['v3_signal_count_candidate']) for r in edge_rows),
    'mapping_outcomes_on_candidate_links':dict(outcomes),
    'edge_signal_direction_status_counts':dict(expected_status),
    'source_graphml_sha256':file_hashes['old'],
    'new_graphml_sha256':file_hashes['signal_direction'],
    'review_radius_m':NEARBY_RADIUS_M,
    'quality_notes':[
        '已纠正方向映射原报告的未关联灯数：7个，不是0个；此修正不修改任何GraphML。',
        '四个仅反向信号灯原候选已确认不适用，附近其他道路只是空间候选，不能自动视为同一红绿灯控制。',
        '缺方向或歧义灯仍统一采用每灯30秒模拟等待；实际红绿灯周期未经测量。',
        '完整性与数据一致性PASS，不等于4个异常对象的现实通行关系已人工核实。',
    ],
    'report_files':['nanshan_signal_direction_validation_corrected.json',
                    'four_opposite_only_signals.csv','four_signals_nearby_edges_full.csv',
                    'four_signals_points.geojson','four_signals_nearby_roads.geojson',
                    'originally_unlinked_seven_signals.csv'],
})
(OUT/'nanshan_signal_direction_validation_corrected.json').write_text(
    json.dumps(corrected,ensure_ascii=False,indent=2),encoding='utf-8')
print('数据结构与方向映射全量一致：PASS')
print('未关联红绿灯：',len(unlinked),'（原报告写成0，已在修正版报告纠正）')
print('仅反向候选、需要人工空间核查：',len(cases),'个')
for c in cases:
    print('  ',c['signal_id'],'原边=',c['original_linked_edge_ids_json'],
          '附近10米其他边=',c['nearby_other_edges_within_10m'],
          '附近20米其他边=',c['nearby_other_edges_within_20m'])
print('未确认的候选信号灯继续统一30秒模拟等待，不做删除。')
print('修正报告：',OUT/'nanshan_signal_direction_validation_corrected.json')
print('四例详表：',OUT/'four_opposite_only_signals.csv')
print('QGIS数据：',OUT/'four_signals_points.geojson',OUT/'four_signals_nearby_roads.geojson')