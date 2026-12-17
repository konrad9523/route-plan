#[AI]
# 高德景点 + 充电设施完整明细整理（南山/深圳/广东）；全量只读原CSV和SQLite，不调用API、不覆盖旧数据
# 本Cell不会重新分类充电站或重新关联道路；直接复用前一轮分类结果与原始POI—边关联。
# 输出两个POI主表、六份逐条关联、核查报告；全部保留原始ID与来源信息。
from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime
import csv, hashlib, json, sqlite3, sys

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
ROOT = next((p for p in (Path.cwd(), *Path.cwd().parents)
             if (p/'workspaces'/'A1_数据'/'01_路网清单').is_dir()), None)
if ROOT is None:
    raise FileNotFoundError('请在 route-plan-main 项目目录内运行Notebook。')
BASE = ROOT/'workspaces'/'A1_数据'/'01_路网清单'
RAW_POI = BASE/'dem_poi'/'02_POI明细与道路关联'/'02_POI明细与道路关联'
CLASS_PARENT = BASE/'dem_poi'/'03_充电设施分类修复'
DBDIR = BASE/'sqlite_new_version'
OUT = BASE/'dem_poi'/'04_POI完整明细整理'/('run_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
REGIONS = {'nanshan':27893, 'shenzhen':176971, 'guangdong':2302459}


def sha256(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(4*1024*1024),b''):
            h.update(b)
    return h.hexdigest()


def read_rows(path, need_fields, table_name):
    if not path.is_file():
        raise FileNotFoundError(f'{table_name}文件不存在：{path}')
    with path.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        missing = set(need_fields)-set(fields)
        if missing:
            raise ValueError(f'{table_name}缺少字段{sorted(missing)}：{path}')
        for row in reader:
            yield fields, row


def load_catalog(path, kind, need, report):
    catalog = {}
    fields = None
    bad = []
    count = 0
    for hdr, r in read_rows(path, need, kind):
        if fields is None: fields = hdr
        count += 1
        pid = (r.get('amap_id') or '').strip()
        if not pid:
            bad.append({'row':count,'issue':'empty_poi_id'})
            continue
        if pid in catalog:
            bad.append({'row':count,'issue':'duplicate_poi_id','amap_id':pid})
            continue
        try:
            lon=float(r['lon_wgs84']); lat=float(r['lat_wgs84'])
            if not (-180<=lon<=180 and -90<=lat<=90):
                raise ValueError('coordinate_out_of_range')
        except (KeyError, ValueError, TypeError):
            bad.append({'row':count,'issue':'invalid_wgs84_coordinate','amap_id':pid})
            # 保留记录（不伪造坐标），但明确记录异常
        catalog[pid] = r
    report['catalogs'][kind]={'input_rows':count,'unique_pois':len(catalog),
                              'errors':len(bad),'error_examples':bad[:20],
                              'source_path':str(path.relative_to(BASE)),
                              'source_sha256':sha256(path)}
    return catalog,fields or [],bad


def write_csv(path, headers, rows):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=headers,extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)

# ==== 1. 确认输入版本（优先采用最新充电分类成果）====
charge_source = RAW_POI/'明细'/'guangdong_charging_pois.csv'
scenic_source = RAW_POI/'明细'/'guangdong_scenic_pois.csv'
classified_files=sorted(CLASS_PARENT.glob('run_*/guangdong_charging_pois_classified.csv'),
                        key=lambda p:p.stat().st_mtime if p.is_file() else 0, reverse=True)
if not classified_files:
    raise FileNotFoundError('找不到上一轮的 guangdong_charging_pois_classified.csv。\n'
                            f'预期在 {CLASS_PARENT}/run_*/ 下；请确认上一轮分类成果没有移动。')
classified_source = classified_files[0]

required = [charge_source,scenic_source,classified_source]
for region in REGIONS:
    required.extend([RAW_POI/'道路关联'/f'{region}_charging_edge_links.csv',
                     RAW_POI/'道路关联'/f'{region}_scenic_edge_links.csv'])
missing=[str(p) for p in required if not p.is_file()]
if missing:
    raise FileNotFoundError('缺少输入文件（不会生成不完整的成果）：\n'+'\n'.join(missing))
print('原始POI与关联目录：',RAW_POI)
print('分类结果：',classified_source)
print('结果目录：',OUT)

report={'generated_at':datetime.now().isoformat(timespec='seconds'),
        'scope':'amap_poi_master_and_existing_edge_links_no_sqlite_writes',
        'result':'PENDING', 'catalogs':{}, 'regions':{}, 'source_files':{}, 'output_files':{},
        'method':'保留原POI及逐条边关联，按amap_id/poi_id联结，不重匹配道路，不改变边编号'}

orig_charge,orig_headers,issues_charge=load_catalog(charge_source,'charging_raw',
        ('amap_id','name','lon_wgs84','lat_wgs84'),report)
cls_charge,cls_headers,issues_cls=load_catalog(classified_source,'charging_classified',
        ('amap_id','facility_class','access_status','route_car_candidate'),report)
scenic,sc_headers,issues_scenic=load_catalog(scenic_source,'scenic',
        ('amap_id','name','lon_wgs84','lat_wgs84'),report)
missing_cls=set(orig_charge)-set(cls_charge)
extra_cls=set(cls_charge)-set(orig_charge)
print(f'充电原表 {len(orig_charge):,}，分类表 {len(cls_charge):,}，景点 {len(scenic):,}')
print('充电原表未分类ID：',len(missing_cls),'分类表多余ID：',len(extra_cls))

# 最终充电主表：原始所有字段 + 已分类的字段；没有重分类，也不会丢掉被排除的POI。
cls_added=[h for h in cls_headers if h not in orig_headers]
charge_master_headers=orig_headers+cls_added+['source_dataset','poi_kind']
charge_master=[]
for pid,orig in orig_charge.items():
    out=dict(orig)
    if pid in cls_charge:
        out.update({h:cls_charge[pid].get(h,'') for h in cls_added})
    out.update(source_dataset='amap',poi_kind='charging')
    charge_master.append(out)
scenic_master_headers=sc_headers+['source_dataset','poi_kind']
scenic_master=[{**row,'source_dataset':'amap','poi_kind':'scenic'} for row in scenic.values()]
OUT.mkdir(parents=True,exist_ok=False)
write_csv(OUT/'amap_charging_poi_master_full.csv',charge_master_headers,charge_master)
write_csv(OUT/'amap_scenic_poi_master_full.csv',scenic_master_headers,scenic_master)

issues_count = len(issues_charge)+len(issues_cls)+len(issues_scenic)+len(missing_cls)+len(extra_cls)
report['charge_master_consistency']={'source_not_in_classified':len(missing_cls),
                                     'classified_not_in_source':len(extra_cls),
                                     'examples_source_not_in_classified':sorted(missing_cls)[:10],
                                     'examples_classified_not_in_source':sorted(extra_cls)[:10]}

# ==== 2. 全量检查六份关联，保存已与主表确认对应的关联 ==== 
for region,n_edges in REGIONS.items():
    reg_report={}
    for kind,master in [('charging',orig_charge),('scenic',scenic)]:
        src=RAW_POI/'道路关联'/f'{region}_{kind}_edge_links.csv'
        output=OUT/region/f'amap_{kind}_edge_links_full.csv'
        output.parent.mkdir(parents=True,exist_ok=True)
        header=None; count=0; good=0; unknown=0; bad_edge=0; duplicate=0; bad_distance=0
        seen=set(); pois=set(); covered=set(); facility_counts=Counter(); status_counts=Counter()
        errors=[]
        with output.open('w',encoding='utf-8-sig',newline='') as fo:
            writer=None
            for hdr,row in read_rows(src,('poi_id','edge_order','distance_m'),kind):
                if header is None:
                    header=hdr
                    extra=(['facility_class','access_status','route_car_candidate'] if kind=='charging' else [])
                    writer=csv.DictWriter(fo,fieldnames=hdr+extra,extrasaction='ignore')
                    writer.writeheader()
                count+=1
                pid=row['poi_id'].strip(); eo=row['edge_order'].strip()
                reason=None
                if pid not in master:
                    reason='poi_id_not_in_master';unknown+=1
                else:
                    try:
                        e=int(eo)
                        if e<0 or e>=n_edges: raise ValueError()
                    except (ValueError,TypeError):
                        reason='edge_order_out_of_range';bad_edge+=1
                try:
                    dist=float(row['distance_m'])
                    if not (0 <= dist <= (60.10 if kind=='charging' else 80.10)):
                        raise ValueError()
                except (ValueError,TypeError):
                    if reason is None:reason='invalid_distance_or_radius';bad_distance+=1
                if reason is None:
                    key=(pid,int(eo))
                    if key in seen:
                        reason='duplicate_poi_edge_pair';duplicate+=1
                    else:seen.add(key)
                if reason is not None:
                    if len(errors)<25:errors.append({'csv_row':count+1,'poi_id':pid,'edge_order':eo,'reason':reason})
                    continue
                if kind=='charging':
                    cr=cls_charge.get(pid,{})
                    for f in ('facility_class','access_status','route_car_candidate'):
                        row[f]=cr.get(f,'')
                    facility_counts[row['facility_class']]+=1
                    status_counts[row['route_car_candidate']]+=1
                writer.writerow(row)
                good+=1;pois.add(pid);covered.add(int(eo))
            if writer is None:
                raise ValueError(f'空或无表头关联文件：{src}')
        reg_report[kind]={'input_link_rows':count,'valid_link_rows':good,
                          'unique_linked_pois':len(pois),'covered_directed_edges':len(covered),
                          'missing_poi_ids':unknown,'invalid_edge_ids':bad_edge,
                          'duplicate_poi_edge_links':duplicate,'distance_errors':bad_distance,
                          'issues_examples':errors,'source_sha256':sha256(src)}
        if kind=='charging':
            reg_report[kind]['facility_class_link_counts']=dict(facility_counts)
            reg_report[kind]['route_car_candidate_link_counts']=dict(status_counts)
        issues_count += count-good
        print(f'[{region}] {kind}: 输入{count:,}条，关联POI{len(pois):,}个，'
              f'输出{good:,}条，问题{count-good:,}条')
    report['regions'][region]=reg_report

# ==== 3. 记录版本与质量，检查当前路网一致性（只读） ====
for reg, expected in REGIONS.items():
    db=DBDIR/f'{reg}.sqlite'
    if not db.is_file():
        report['regions'][reg]['sqlite_check']='source_sqlite_missing'
        issues_count+=1
        continue
    try:
        con=sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)
        actual=con.execute('SELECT COUNT(*) FROM edges').fetchone()[0]
        con.close()
        report['regions'][reg]['sqlite_check']='PASS' if actual==expected else f'COUNT_MISMATCH_{actual}'
        report['regions'][reg]['source_sqlite_sha256']=sha256(db)
        report['regions'][reg]['source_sqlite_bytes']=db.stat().st_size
        if actual!=expected: issues_count+=1
    except Exception as exc:
        report['regions'][reg]['sqlite_check']=f'ERROR_{type(exc).__name__}: {str(exc)[:100]}'
        issues_count+=1

for f in OUT.rglob('*.csv'):
    report['output_files'][str(f.relative_to(OUT)).replace('\\','/')]=sha256(f)
report['total_issues']=issues_count
report['result']='PASS' if issues_count==0 else 'NEEDS_REVIEW'
report['limitations']=[
    'POI来源为高德采集结果，坐标为之前处理的WGS84；仅检查字段/关联有效性，不证明坐标的实测精度',
    'POI在60m（充电）或80m（景观）内关联驾驶道路仅是候选，不等于真实入口或可达性',
    '景点评分和等级线索来自原始明细，不自动补全缺失项或判断实际景观质量',
    '汽车充电分类沿用上一轮分类成果；开放权限、实时可用性仍未被验证',
    '只产出CSV与JSON，源SQLite/POI/边关联文件完全不修改'
]
report_path=OUT/'poi_full_detail_validation.json'
report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print('\n整理结果：',report['result'],'; 问题总量：',issues_count)
print('完整目录：',OUT)
print('验收报告：',report_path)
print('数据库保持原样。若状态NEEDS_REVIEW，请先检查报告，不把结果直接入库。')