#[AI]
# 深圳机动车路网速度覆盖率：只读路网 + 原始速度 + 第1~6轮增量；不调用API，不写回SQLite。
# 将本脚本或同名 Notebook 放在 route-plan-main 项目内运行。
# 口径：全时段=任何可用标签的合格记录并集；五个命名时段=仅对应标签的合格并集。
# 非预设时段标签不丢失：仅计入全时段，并单独给出诊断；未识别标签不得猜测映射。
from __future__ import annotations
import csv, hashlib, json, math, sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

REGION = 'shenzhen'
SLOTS = ('morning', 'noon', 'evening', 'evening_late', 'night')
SLOT_CN = {'morning':'早高峰(07:00-10:00)', 'noon':'日间(10:00-17:00)',
           'evening':'晚高峰(17:00-20:00)', 'evening_late':'晚间(20:00-22:00)',
           'night':'夜间(22:00-次日07:00)'}
MIN_PTS, MIN_SPEED, MAX_SPEED = 5, 0.0, 130.0
EXPECTED_SQLITE_SHA256 = 'd9b9a750ae3c3a275f531047f063cea6b6639d2c3dfa28f075479287d3177777'
ROUNDS = ('speed_round_01', 'speed_round_02', 'speed_round_03', 'speed_round_04',
          'speed_round_05_long_corridor_pilot_noon', 'speed_round_06_long_corridor_2h_noon')
# 本地独立新目录；可以调整根目录，默认自动寻找项目。
BASE_DIR = None

# 路网转换器所保留的机动车候选道路类型；实际入口权限已在上游构图时筛选。
MOTOR_HIGHWAYS = {'motorway','motorway_link','trunk','trunk_link','primary','primary_link',
                  'secondary','secondary_link','tertiary','tertiary_link','unclassified',
                  'residential','living_street','service'}
ARTERIAL_HIGHWAYS = {'motorway','motorway_link','trunk','trunk_link','primary','primary_link',
                     'secondary','secondary_link','tertiary','tertiary_link'}


def locate_base():
    if BASE_DIR:
        base=Path(BASE_DIR).expanduser().resolve()
        if not (base/'sqlite_new_version'/'shenzhen.sqlite').is_file():
            raise FileNotFoundError(f'BASE_DIR 指向的目录缺少 sqlite_new_version/shenzhen.sqlite: {base}')
        return base
    rel=Path('workspaces')/'A1_数据'/'01_路网清单'
    starts=[Path.cwd()]
    if '__file__' in globals(): starts.append(Path(__file__).resolve().parent)
    for start in starts:
        for parent in (start,*start.parents):
            if (parent/rel/'sqlite_new_version'/'shenzhen.sqlite').is_file():return (parent/rel).resolve()
            if parent.name=='01_路网清单' and (parent/'sqlite_new_version'/'shenzhen.sqlite').is_file():return parent.resolve()
    raise FileNotFoundError('找不到项目路网目录；请将 Notebook 放到 route-plan-main 内，或手动填写 BASE_DIR')


def sha256(file):
    h=hashlib.sha256()
    with Path(file).open('rb') as f:
        for part in iter(lambda:f.read(8*1024*1024),b''):h.update(part)
    return h.hexdigest()


def classify_highway(raw):
    s=str(raw or '').strip().lower()
    # OSM 多标签可能序列化为分号、JSON数组或 Python 字符串数组。
    if not s:return 'unknown'
    if s.startswith('['):
        try:
            import ast
            seq=ast.literal_eval(s)
            if isinstance(seq,(list,tuple,set)):
                for val in seq:
                    t=str(val).strip().lower()
                    if t in MOTOR_HIGHWAYS:return t
        except (ValueError,SyntaxError,TypeError):pass
    parts=s.replace('\\\"','').replace('"','').replace("'",'').replace('[','').replace(']','').replace('|',';').replace(',',';').split(';')
    for part in parts:
        t=part.strip()
        if t in MOTOR_HIGHWAYS:return t
    return s if len(s)<80 else s[:77]+'...'


def load_network(dbpath):
    con=sqlite3.connect(f'{dbpath.as_uri()}?mode=ro',uri=True)
    try:
        table_names={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'edges' not in table_names:raise ValueError('源路网没有 edges 表，不能统计道路覆盖率')
        names={r[1] for r in con.execute('PRAGMA table_info(edges)')}
        required={'edge_order','highway'}
        if not required.issubset(names):raise ValueError(f'edges 缺少 {sorted(required-names)}')
        edge2type={}
        duplicate=0
        for eo,highway in con.execute('SELECT edge_order, highway FROM edges'):
            if eo is None:continue
            eo=int(eo)
            if eo in edge2type:duplicate+=1
            edge2type[eo]=classify_highway(highway)
        if duplicate:raise ValueError(f'edges 中 edge_order 重复 {duplicate} 条')
        if not edge2type:raise ValueError('路网无道路记录')
        return edge2type
    finally:con.close()


def source_paths(base):
    original=base/'dem_poi'/'03_时段速度'/'03_时段速度'/f'{REGION}_timeslot_edge_speed.csv'
    inc_base=base/'dem_poi'/'07_增量时段速度采集'
    paths=[('original',original)]
    for rid in ROUNDS:
        p=inc_base/rid/REGION/f'{REGION}_timeslot_edge_speed_INCREMENT.csv'
        paths.append((rid,p))
    missing=[str(p) for _,p in paths if not p.is_file()]
    if missing:raise FileNotFoundError('历史数据不全，不能报告完整覆盖率。缺少：\n'+'\n'.join(missing))
    return paths


def collect_qualified(sources,edge2type):
    # 五个明确时段的并集：不把同一edge_order的跨批次记录累加匹配点。
    covered={slot:set() for slot in SLOTS}
    before06={slot:set() for slot in SLOTS}
    # 全时段不要求标签恰好在SLOTS中；它与原采集器历史覆盖计数保持相同口径。
    all_network=set(); old_all_network=set()
    all_raw=set(); old_all_raw=set()
    unknown_slot_qualified_edges=defaultdict(set)
    unknown_slots=Counter(); unknown_qualified_rows=Counter(); orphan=Counter()
    audit=[]
    for label,path in sources:
        count=valid=qualified=qualified_any_onnet=0
        with path.open('r',encoding='utf-8-sig',newline='') as f:
            reader=csv.DictReader(f)
            needed={'edge_order','slot_label','sample_pts','speed_kmh'}
            if not needed.issubset(reader.fieldnames or []):
                raise ValueError(f'{path} 缺少字段 {sorted(needed-set(reader.fieldnames or []))}')
            for r in reader:
                count+=1
                try:
                    eo=int(r['edge_order']);n=int(r['sample_pts']);v=float(r['speed_kmh'])
                except (TypeError,ValueError):
                    continue
                slot=str(r['slot_label'] or '').strip()
                known=slot in SLOTS
                in_network=eo in edge2type
                if not known:unknown_slots[slot]+=1
                if not in_network:orphan[label]+=1
                # 即使标签不在五时段，合格道路仍属于“有速度观测的全时段并集”。
                ok=n>=MIN_PTS and math.isfinite(v) and MIN_SPEED<v<=MAX_SPEED
                if ok:
                    all_raw.add(eo)
                    if label!='speed_round_06_long_corridor_2h_noon':old_all_raw.add(eo)
                    if not known:
                        unknown_qualified_rows[slot]+=1
                        if in_network:unknown_slot_qualified_edges[slot].add(eo)
                    if in_network:
                        qualified_any_onnet+=1
                        all_network.add(eo)
                        if label!='speed_round_06_long_corridor_2h_noon':old_all_network.add(eo)
                if not known or not in_network:
                    continue
                valid+=1
                if ok:
                    qualified+=1
                    covered[slot].add(eo)
                    if label!='speed_round_06_long_corridor_2h_noon':before06[slot].add(eo)
        audit.append({'批次':label,'记录总数':count,'合法路网及时段记录数':valid,
                      '五时段合格记录数':qualified,'全时段有效路网合格记录数':qualified_any_onnet,
                      '源文件SHA256':sha256(path),'路径':str(path)})
        print(f'[读取] {label}: {count:,} 行，命名时段合格记录 {qualified:,} 行',flush=True)
    known_all=set().union(*covered.values())
    unknown_only=all_network-known_all
    diagnostic={
        '全时段原采集器口径_不检查路网及标签_合格边数':len(all_raw),
        '全时段项目路网口径_不限时段标签_合格边数':len(all_network),
        '五个预设时段并集_合格边数':len(known_all),
        '仅由未识别时段提供合格记录_道路数':len(unknown_only),
        '原采集器口径中不属于当前edges的合格边数':len(all_raw-all_network),
        '全时段_第六轮前原采集器口径':len(old_all_raw),
        '全时段_第六轮前项目路网口径':len(old_all_network),
        '未识别时段标签全部行数':dict(unknown_slots),
        '未识别时段标签合格行数':dict(unknown_qualified_rows),
        '未识别时段合格道路数_按标签':{k:len(v) for k,v in unknown_slot_qualified_edges.items()},
        '无效edge_order行数_按来源':dict(orphan)
    }
    return covered,before06,all_network,old_all_network,audit,diagnostic


def pct(num,den):return round(100.0*num/den,2) if den else None


def summarize(groups,covered,before06,all_network,old_all_network):
    rows=[]
    for group_name,denom in groups.items():
        n=len(denom)
        for slot in ('all',*SLOTS):
            current=all_network if slot=='all' else covered[slot]
            old=old_all_network if slot=='all' else before06[slot]
            got=len(current.intersection(denom))
            oldcount=len(old.intersection(denom))
            rows.append({'路网口径':group_name,'时段':slot,
                         '时段说明':'任一有效合格记录（含未识别时段标签）' if slot=='all' else SLOT_CN[slot],
                         '分母有向道路边数':n,'第六轮前合格边数':oldcount,'第六轮后合格边数':got,
                         '第六轮新增合格边数':got-oldcount,'第六轮前覆盖率%':pct(oldcount,n),
                         '第六轮后覆盖率%':pct(got,n),'增加百分点':round(100*(got-oldcount)/n,2) if n else None,
                         '尚未合格边数':n-got})
    return rows


def export_csv(path,rows,columns=None):
    if not rows:return
    fields=columns or list(rows[0].keys())
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore')
        w.writeheader();w.writerows(rows)


def main():
    base=locate_base()
    dbpath=base/'sqlite_new_version'/f'{REGION}.sqlite'
    print('[只读检查] 路网:',dbpath,flush=True)
    dbsha=sha256(dbpath)
    if dbsha!=EXPECTED_SQLITE_SHA256:
        raise ValueError(f'路网SHA256不匹配。实际 {dbsha}，预期 {EXPECTED_SQLITE_SHA256}。不可跨版本合并 edge_order。')
    edge2type=load_network(dbpath)
    by_type=defaultdict(set)
    for eo,cls in edge2type.items():by_type[cls].add(eo)
    nonmotor=sorted((t,len(ids)) for t,ids in by_type.items() if t not in MOTOR_HIGHWAYS)
    if nonmotor:
        print('[注意] 发现机动车允许类型之外的 highway 标签：',nonmotor[:20],flush=True)
    # 全路网是转换器已筛选后的机动车网络；另外单列显式道路类型集合用于透明核查。
    all_ids=set(edge2type)
    allowed=set().union(*(by_type[t] for t in MOTOR_HIGHWAYS if t in by_type)) if by_type else set()
    arterial=set().union(*(by_type[t] for t in ARTERIAL_HIGHWAYS if t in by_type)) if by_type else set()
    groups={'已转换机动车路网(全部edges)':all_ids,
            '常规可驾车道路(白名单highway)':allowed,
            '主干及以上/次干/三级路(含link)':arterial}
    for t in sorted(by_type):groups[f'highway={t}']=by_type[t]
    source_list=source_paths(base)
    covered,old,all_network,old_all_network,audit,diagnostic=collect_qualified(source_list,edge2type)
    summary=summarize(groups,covered,old,all_network,old_all_network)
    index={(r['路网口径'],r['时段']):r for r in summary}
    overall=index[('已转换机动车路网(全部edges)','all')]
    noon=index[('已转换机动车路网(全部edges)','noon')]
    # 之前的预期值取自采集验收，它不验证slot_label和路网归属；
    # 若有差异只报告原因，不能为凑预期值强行改数，也不能阻止输出诊断。
    expected={'全时段合格边数':27957,'noon合格边数':22103,
              '第六轮前全时段合格边数':26215,'第六轮前noon合格边数':19242}
    checks={
        '全时段合格边数':overall['第六轮后合格边数'],
        'noon合格边数':noon['第六轮后合格边数'],
        '第六轮前全时段合格边数':overall['第六轮前合格边数'],
        '第六轮前noon合格边数':noon['第六轮前合格边数']}
    mismatches=({k:{'本次值':checks[k],'历史验收预期值':v} for k,v in expected.items()
                 if checks[k]!=v} if len(all_ids)==176971 else {})
    if mismatches:
        print('[差异提醒] 与旧版采集验收有数字差异，将输出诊断，不会中止：',mismatches,flush=True)
    if diagnostic['仅由未识别时段提供合格记录_道路数']:
        print('[发现] 未识别时段独有合格边',diagnostic['仅由未识别时段提供合格记录_道路数'],
              '；它们计入全时段，但不擅自计入任何一个具体时段。',flush=True)
        print('        时段标签：',diagnostic['未识别时段标签全部行数'],flush=True)
    diagnostic['历史验收检查差异']=mismatches
    parent=base/'dem_poi'/'13_深圳机动车速度覆盖率复核'
    out=parent/'after_round06_20261126_修正时段口径'
    if out.exists():out=parent/('after_round06_20261126_修正时段口径_'+datetime.now().strftime('%H%M%S'))
    out.mkdir(parents=True,exist_ok=False)
    export_csv(out/'五时段覆盖率汇总.csv',summary[:18])  # 3个总体口径 × 6类时段
    export_csv(out/'按道路类型与时段覆盖率.csv',summary[18:])
    export_csv(out/'历史数据读取核查.csv',audit)
    (out/'未识别时段与计数差异诊断.json').write_text(json.dumps(diagnostic,ensure_ascii=False,indent=2),encoding='utf-8')
    manifest={'status':'CHECK_REVIEW' if mismatches else 'OK','no_api_calls':True,
              'source_sqlite':str(dbpath),'source_sqlite_sha256':dbsha,
              'network_edges':len(all_ids),'white_list_drivable_edges':len(allowed),
              'arterial_edges':len(arterial),'unknown_highway_types':nonmotor,
              'historical_files':audit,
              'qualification':f'sample_pts>={MIN_PTS}, {MIN_SPEED}<speed_kmh<={MAX_SPEED}',
              'aggregation':'全时段取全部合格记录的edge_order并集；五个时段按原标签分组；跨批次不累加sample_pts',
              'diagnostic':diagnostic,
              'report_dir':str(out)}
    (out/'覆盖率计算说明与校验.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    print('\n===== 深圳五时段覆盖率（项目机动车路网） =====',flush=True)
    for slot in ('all',*SLOTS):
        r=index[('已转换机动车路网(全部edges)',slot)]
        print(f'{slot:<13} {r["第六轮后合格边数"]:>7,}/{r["分母有向道路边数"]:,}  '
              f'覆盖率 {r["第六轮后覆盖率%"]:5.2f}%  第六轮新增 {r["第六轮新增合格边数"]:,}',flush=True)
    print('[完成] 输出目录:',out,flush=True)
    print('源 SQLite、前六轮增量、原始速度均未修改；没有调用API。',flush=True)
    print('[校验] 原采集器口径：',diagnostic['全时段原采集器口径_不检查路网及标签_合格边数'],
          '；项目路网口径：',diagnostic['全时段项目路网口径_不限时段标签_合格边数'],flush=True)
    return summary

if __name__=='__main__':
    main()