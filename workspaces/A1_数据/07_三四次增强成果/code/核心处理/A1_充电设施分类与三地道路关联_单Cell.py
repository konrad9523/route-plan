#[AI]
# A1 路网数据质量完善：广东充电设施分类，南山区/深圳市/广东省三地有向边关联筛选。
# 不请求高德API，不更改原始CSV和SQLite；保留所有原始POI及关联，只另建汽车充电候选集合。
# 每种分类都是基于高德POI标签/名称的证据判断，不代表实地核实的开放状态、功率或车位可用性。
from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime
import csv, hashlib, json, math, re

ROOT = next((p for p in (Path.cwd(), *Path.cwd().parents)
             if (p/'workspaces'/'A1_数据'/'01_路网清单').is_dir()), None)
if ROOT is None:
    raise FileNotFoundError('请在route-plan-main项目目录内运行本Cell。')
BASE = ROOT/'workspaces'/'A1_数据'/'01_路网清单'
SRC = BASE/'dem_poi'/'02_POI明细与道路关联'
OUT = BASE/'dem_poi'/'03_充电设施分类修复'/('run_'+datetime.now().strftime('%Y%m%d_%H%M%S'))

REGIONS = {'nanshan': 27893, 'shenzhen': 176971, 'guangdong': 2302459}
CITIES = {'广州市','深圳市','珠海市','汕头市','佛山市','韶关市','湛江市','肇庆市','江门市',
          '茂名市','惠州市','梅州市','汕尾市','河源市','阳江市','清远市','东莞市','中山市',
          '潮州市','揭阳市','云浮市'}
RE_TWO = re.compile(r'电动自行车|电动单车|电单车|两轮|电瓶车|电动摩托|摩托车充电|摩托充电|换电柜|骑手换电|哈啰换电|智租换电|共享单车充电|小牛电动充电|雅迪充电')
RE_MIXED = re.compile(r'充换电|充电换电|换电充电|充电.*换电|换电.*充电')
RE_SWAP = re.compile(r'换电站|换电中心|换电服务|蔚来换电|奥动换电|重卡换电|电池更换站')
RE_CAR_NAME = re.compile(r'汽车充电|电动汽车充电|新能源车充电|新能源汽车充电|特斯拉.*充电|超级充电站|超充站|汽车快充|车用充电')
RE_CHARGE = re.compile(r'充电|充能|充桩|超充|快充|充换电|电桩')
RE_IRRELEVANT = re.compile(r'充电宝|手机充电|电力营业厅|充话费|充气站')
RE_CLOSED = re.compile(r'暂停营业|停止营业|停止运营|永久关闭|暂停使用|暂不营业|已关闭|关闭中|未营业|尚未营业|停运|已解约|已停用|已拆除|停止服务')
RE_PRIVATE = re.compile(r'不对外开放|内部专用|仅供内部|只对内部|私人充电|私人桩|仅限.*(车|用)|不对外服务|非公共|员工专用|公交专用|车队专用')


def sha256(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(8*1024*1024),b''):
            h.update(chunk)
    return h.hexdigest()


def locate(folder, filename):
    """兼容组员交付目录重复嵌套一层的情况；有不同版本时拒绝猜测。"""
    hits = sorted((p for p in SRC.rglob(filename)
                   if p.parent.name==folder or folder in p.parts), key=lambda p:(len(p.parts),str(p)))
    if not hits:
        raise FileNotFoundError(f'缺少 {folder}/{filename}，搜索目录：{SRC}')
    if len(hits)>1:
        hashes={sha256(p) for p in hits}
        if len(hashes)!=1:
            raise ValueError(f'找到多份内容不同的 {filename}，请清理或指定唯一版本：{hits}')
    return hits[0]


def read_csv(path):
    with path.open('r',encoding='utf-8-sig',newline='') as f:
        reader=csv.DictReader(f)
        if not reader.fieldnames: raise ValueError(f'没有表头：{path}')
        rows=list(reader)
        return list(reader.fieldnames),rows


def geographic_status(r):
    try:
        lon,lat=float(r['lon_wgs84']),float(r['lat_wgs84'])
        valid=math.isfinite(lon) and math.isfinite(lat)
    except (KeyError,ValueError,TypeError): valid=False;lon=lat=0
    if not valid: return 'coordinate_invalid'
    # 广义广东外包矩形只用于拦截省外；并非行政区精确边界。
    bounds=(109<=lon<=118 and 20<=lat<=27)
    city=(r.get('cityname','').strip() in CITIES)
    if bounds and city:return 'in_guangdong_candidate'
    if not bounds and not city:return 'outside_guangdong'
    return 'geo_city_conflict_review'


def classify(r):
    name=(r.get('name') or '').strip()
    typ=r.get('type') or ''
    codes={c.strip() for c in (r.get('typecode') or '').split('|')}
    carcode=bool(codes&{'011100','011103','011104'})
    swapcode='011101' in codes or ('换电站' in typ and '充电站' not in typ)
    # 当描述明确“电单车禁充”等禁止两轮车时，不可作为两轮充电证据。
    two_hits=[m.group() for m in RE_TWO.finditer(name)
              if not re.search(re.escape(m.group())+r'.{0,5}(禁充|禁止|不支持)',name)]
    if RE_CLOSED.search(name): access='reported_closed_or_paused'
    elif RE_PRIVATE.search(name): access='reported_restricted'
    elif codes&{'011103','011104'}: access='special_or_personal_unverified'
    else: access='unknown_not_verified'

    if two_hits:
        return 'two_wheeler_facility','high','name_two_wheeler:'+two_hits[0],access
    if RE_IRRELEVANT.search(name) and not RE_CAR_NAME.search(name):
        return 'not_car_charging','high','name_unrelated_category',access
    if (swapcode or RE_SWAP.search(name)) and not RE_MIXED.search(name):
        return 'car_swap_candidate','medium','swap_station_evidence',access
    if carcode:
        if RE_MIXED.search(name): reason='tag_car_charging_and_mixed_charge_swap'
        else: reason='amap_car_charging_typecode'
        return 'car_charging_candidate','high',reason,access
    if RE_CAR_NAME.search(name):
        return 'car_charging_candidate','medium','name_explicit_car_charging',access
    if RE_SWAP.search(name):
        return 'car_swap_candidate','medium','name_swap_station',access
    if RE_CHARGE.search(name):
        return 'needs_manual_review','low','generic_charging_without_car_classification',access
    return 'not_car_charging','medium','no_car_charging_evidence',access


print('1/4 查找输入文件和核对表头...')
pfile=locate('明细','guangdong_charging_pois.csv')
link_paths={name:locate('道路关联',f'{name}_charging_edge_links.csv') for name in REGIONS}
poifields,pois=read_csv(pfile)
required={'amap_id','name','type','typecode','cityname','lon_wgs84','lat_wgs84'}
assert required.issubset(poifields),f'POI缺失字段：{required-set(poifields)}'
if len({p['amap_id'] for p in pois})!=len(pois) or any(not p['amap_id'] for p in pois):
    raise ValueError('POI amap_id存在空值或重复，不能继续。')
master={p['amap_id']:p for p in pois}

print('2/4 分类全部POI、标记省外记录和开放状态...')
class_rows=[]; classes={};geo=Counter(); cls=Counter();access_counts=Counter()
for p in pois:
    cl,conf,reason,access=classify(p)
    g=geographic_status(p)
    car_ok=cl=='car_charging_candidate' and g=='in_guangdong_candidate' and access=='unknown_not_verified'
    row={**p,'facility_class':cl,'classification_confidence':conf,'classification_basis':reason,
         'geography_status':g,'access_status':access,
         'route_car_candidate':int(car_ok)}
    class_rows.append(row)
    classes[p['amap_id']]=row
    geo[g]+=1;cls[cl]+=1;access_counts[access]+=1

print('3/4 逐地区全量筛选汽车候选关联与重新聚合边计数...')
results={}; staged={}; error_samples=[]
for name,n_edges in REGIONS.items():
    linkfields,links=read_csv(link_paths[name])
    needed={'poi_id','edge_order','distance_m'}
    if not needed.issubset(linkfields):raise ValueError(f'{name}关联缺失字段：{needed-set(linkfields)}')
    seen=set(); selected=[]; review_links=[]; unmatched=Counter(); linked_class=Counter(); linked_geo=Counter()
    distances=[]; bad=[]; all_link_ids=set()
    for i,link in enumerate(links,2):
        pid=link['poi_id']; order_txt=link['edge_order']
        if pid not in master:
            bad.append((i,'poi_not_found',pid));continue
        try:
            eo=int(order_txt); dd=float(link['distance_m'])
        except (ValueError,TypeError):
            bad.append((i,'invalid_order_or_distance',pid));continue
        if not(0<=eo<n_edges) or not(math.isfinite(dd) and 0<=dd<=60.01):
            bad.append((i,'invalid_edge_or_distance',pid));continue
        key=(pid,eo)
        if key in seen:bad.append((i,'duplicate_poi_edge_link',pid));continue
        seen.add(key);all_link_ids.add(pid)
        c=classes[pid];linked_class[c['facility_class']]+=1;linked_geo[c['geography_status']]+=1
        enriched={**link,'facility_class':c['facility_class'],'access_status':c['access_status'],
                  'geography_status':c['geography_status'],'classification_basis':c['classification_basis']}
        if c['route_car_candidate']:
            selected.append(enriched)
        elif c['facility_class'] in {'needs_manual_review','car_charging_candidate','car_swap_candidate'}:
            review_links.append(enriched)
    if bad:
        raise ValueError(f'{name}: 检测到{len(bad)}条无效/重复/悬空关联，示例：{bad[:8]}')
    per_edge=defaultdict(lambda:[set(),float('inf')])
    for link in selected:
        eo=int(link['edge_order']);pid=link['poi_id'];dd=float(link['distance_m'])
        per_edge[eo][0].add(pid)
        per_edge[eo][1]=min(dd,per_edge[eo][1])
    count_rows=[{'edge_order':eo,'car_charging_candidate_count':len(val[0]),
                 'car_charging_nearest_m':round(val[1],2)}
                for eo,val in sorted(per_edge.items())]
    selected_fields=list(linkfields)+['facility_class','access_status','geography_status','classification_basis']
    staged[name]=(selected_fields,selected,count_rows,review_links)
    results[name]={'input_link_rows':len(links),'input_unique_pois':len(all_link_ids),
                   'selected_car_charging_link_rows':len(selected),
                   'selected_car_charging_unique_pois':len({x['poi_id'] for x in selected}),
                   'selected_car_charging_covered_edges':len(per_edge),
                   'review_or_excluded_charging_link_rows':len(review_links),
                   'source_link_class_counts':dict(linked_class),
                   'source_link_geo_counts':dict(linked_geo)}
    print(f'  {name}: 原关联{len(links):,}，汽车候选{len(selected):,}，覆盖有向边{len(per_edge):,}')

# 验证通过后，才向新的时间戳目录发布CSV和JSON。历史结果不覆盖。
print('4/4 写出分类主表、三地区关联和验收报告...')
OUT.mkdir(parents=True,exist_ok=False)

def write_csv(path,fields,rows):
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore')
        writer.writeheader();writer.writerows(rows)

class_fields=poifields+['facility_class','classification_confidence','classification_basis',
                       'geography_status','access_status','route_car_candidate']
write_csv(OUT/'guangdong_charging_pois_classified.csv',class_fields,class_rows)
write_csv(OUT/'charging_pois_need_manual_review.csv',class_fields,
          (r for r in class_rows if r['facility_class']=='needs_manual_review'
           or (r['facility_class']=='car_charging_candidate' and not r['route_car_candidate'])
           or r['geography_status']!='in_guangdong_candidate'))
for name,(fields,selected,counts,review) in staged.items():
    write_csv(OUT/f'{name}_car_charging_edge_links.csv',fields,selected)
    write_csv(OUT/f'{name}_car_charging_edge_counts.csv',
              ['edge_order','car_charging_candidate_count','car_charging_nearest_m'],counts)
    # 审核队列，不自动删除原始关联
    write_csv(OUT/f'{name}_charging_links_need_review.csv',fields,review)

report={
    'result':'PASS','scope':'classify_amap_poi_and_filter_existing_links_no_sqlite_writes',
    'generated_at':datetime.now().isoformat(timespec='seconds'),
    'poi_master_rows':len(pois),'poi_class_counts':dict(cls),
    'poi_geo_status_counts':dict(geo),'poi_access_status_counts':dict(access_counts),
    'route_car_candidate_pois_in_guangdong':sum(r['route_car_candidate'] for r in class_rows),
    'regions':results,
    'sources':{str(path.relative_to(BASE)):sha256(path)
               for path in [pfile,*link_paths.values()]},
    'output_files':{p.name:sha256(p) for p in OUT.glob('*.csv')},
    'classification_limits':[
        '分类来自POI名称和高德typecode，不等于现场设施类别确认',
        '无法证明充电桩是否对公众开放、是否空闲、是否适配车辆或实际可达',
        '广东区域仅以城市标签加宽松经纬外包矩形初筛，非正式行政边界判定',
        '不覆盖原有OSM充电字段，不删除任何源POI或源link',
        '专用/个人/暂停/内部等设施暂不进入普通汽车充电候选，保留审核队列',
        '汽车换电站独立分类，不当作可充电设施；两轮车/换电柜排除',
        '邻近道路的候选关联不证明能从该路直接驶入充电站',
    ],
    'manual_review_priority':[
        '请人工核查不能从名称或类别确认汽车用途的记录',
        '请核实充电站营业/开放权限以及各演示站点实际入口',
        '外省城市/坐标记录必须排除，检查采集时同名区县造成的跨省污染',
    ],
}
(OUT/'charging_classification_validation.json').write_text(
    json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print('分类统计：',dict(cls))
print('省外/冲突统计：',dict(geo))
print('候选站点数：',report['route_car_candidate_pois_in_guangdong'])
print('全部完成（未修改SQLite）：',OUT)