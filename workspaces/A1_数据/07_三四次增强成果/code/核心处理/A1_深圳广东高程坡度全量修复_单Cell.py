#[AI]
# A1 路网高程坡度全量修复：深圳市 + 广东省（一个Cell顺序运行）
# 与已完成的南山区口径一致：WGS84测地折线每30m真正插点，Copernicus GLO-30、5x5盒式平滑。
# 广东省使用“按DEM瓦片归档采样请求 -> 单瓦片读取 -> 磁盘数组还原”，避免43块DEM同时驻留内存。
# 只读 sqlite_new_version；只生成三份新文件/区域：节点高程CSV、边坡度CSV、验收JSON。
# 不覆盖旧报告、SQLite、GraphML、原始DEM；一个区域出错不会发布半成品。

from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime
import bisect, csv, gc, hashlib, importlib.util, json, math, os, shutil, sqlite3, struct, tempfile
import numpy as np
from pyproj import Geod

# ===== 1. 参数，延续南山成功的同一套规则 =====
REGIONS = ('shenzhen', 'guangdong')       # 全部处理；某地已成功后重跑可改为 ('guangdong',)
STEP_M = 30.0
SMOOTH_RADIUS_PX = 2                    # 5x5盒式平滑
MIN_GRADE_LENGTH_M = 30.0
MAX_GRADE_PCT = 60.0
MAX_GAIN_PER_KM = 150.0
MIN_SEGMENT_FOR_GRADIENT_M = 20.0
REQUIRE_KNOWN_DB_SHA = True             # 如果数据又更新过，请核对后再手动设为False
# 提供的2026-11-24新版SQLite文件SHA256；用于防止读到旧版本或另一轮尚未核实的结果。
KNOWN_SHA = {
    'shenzhen': 'd9b9a750ae3c3a275f531047f063cea6b6639d2c3dfa28f075479287d3177777',
    'guangdong': 'e68e47ab0b2a20f9d10c04adcb197ddd2b42783a4902d50af51fbb9b29a1e2fe',
}
EXPECTED = {'shenzhen': (85709, 176971), 'guangdong': (1072749, 2302459)}
GEOD = Geod(ellps='WGS84')
RECORD = struct.Struct('<Qdd')           # 采样序号:uint64、经度:float64、纬度:float64
CHUNK_RECORDS = 120_000

ROOT = next((p for p in (Path.cwd(), *Path.cwd().parents)
             if (p/'workspaces'/'A1_数据'/'01_路网清单').is_dir()), None)
if ROOT is None:
    raise FileNotFoundError('请从route-plan-main项目目录运行Notebook。')
BASE = ROOT/'workspaces'/'A1_数据'/'01_路网清单'
DB_DIR = BASE/'sqlite_new_version'
DEM_DIR = BASE/'dem_poi'/'01a_DEM瓦片_43块'
OUT_ROOT = BASE/'dem_poi'/'02_高程坡度修复成果'
assert DB_DIR.is_dir(), f'缺少新版SQLite目录：{DB_DIR}'
assert DEM_DIR.is_dir(), f'缺少DEM瓦片目录：{DEM_DIR}'
readers = sorted((BASE/'dem_poi').rglob('dem_reader.py'))
if not readers:
    raise FileNotFoundError('未找到dem_reader.py：请将组员的完整代码目录放到dem_poi下。')
reader_hashes = {}
for p in readers:
    h = hashlib.sha256(p.read_bytes()).hexdigest()
    reader_hashes.setdefault(h, []).append(p)
if len(reader_hashes) != 1:
    raise RuntimeError('找到不同版本的dem_reader.py，请先选择同一版本：\n' + '\n'.join(map(str, readers)))
DEM_READER = readers[0]
spec = importlib.util.spec_from_file_location('a1_dem_reader_recompute', str(DEM_READER))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
DemTile = module.DemTile
print('高程读取器：', DEM_READER, flush=True)


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda: f.read(8*1024*1024), b''):
            h.update(b)
    return h.hexdigest()


def tile_name(lon, lat):
    x, y = math.floor(lon), math.floor(lat)
    return f'{"N" if y >= 0 else "S"}{abs(y):02d}{"E" if x >= 0 else "W"}{abs(x):03d}.tif'


def parse_linestring(text):
    if not text or not str(text).strip().upper().startswith('LINESTRING'):
        return []
    s = text[text.find('(')+1:text.rfind(')')]
    if not s: return []
    pts = []
    try:
        for item in s.split(','):
            coords = item.strip().split()
            if len(coords) < 2: return []
            lon, lat = float(coords[0]), float(coords[1])
            if not all(map(math.isfinite, (lon,lat))) or not (-180<=lon<=180 and -90<=lat<=90):
                return []
            pts.append((lon, lat))
    except (TypeError, ValueError):
        return []
    return pts


def resample_geodesic(pts, step=30.0):
    """实际沿折线累计里程插值，包括真实首尾；等同南山已检验的采样函数。"""
    if len(pts) < 2: return list(pts)
    segments, cumulative = [], [0.0]
    for a, b in zip(pts, pts[1:]):
        azi, _, d = GEOD.inv(a[0],a[1],b[0],b[1])
        d = max(float(d), 0.0)
        segments.append((azi, d))
        cumulative.append(cumulative[-1] + d)
    total = cumulative[-1]
    if total < 0.001:
        return [pts[0],pts[-1]]
    target = [step*i for i in range(int(total//step)+1)]
    if total-target[-1] <= 0.001:
        target[-1] = total
    else:
        target.append(total)
    result = []
    for d in target:
        if d <= 0:
            result.append(pts[0]); continue
        if d >= total:
            result.append(pts[-1]); continue
        i = min(bisect.bisect_right(cumulative, d)-1, len(segments)-1)
        while i < len(segments)-1 and segments[i][1] < 0.001:
            i += 1
        azi, L = segments[i]
        if L < 0.001:
            result.append(pts[i]); continue
        lon, lat, _ = GEOD.fwd(pts[i][0],pts[i][1],azi,max(0.0,min(L,d-cumulative[i])))
        result.append((float(lon),float(lat)))
    return result


# 基础自测：两顶点长线应产生约101个采样点，闭合折线保留首尾。
test_points = resample_geodesic([(113.9,22.55),(113.9291,22.55)], STEP_M)
assert len(test_points)>50 and test_points[0]==(113.9,22.55) and test_points[-1]==(113.9291,22.55)
assert len(resample_geodesic([(114,22),(114.001,22),(114,22)],STEP_M))>3
print('等距采样函数自测：PASS；示例采样点数',len(test_points),flush=True)


class TileSpool:
    """各DEM瓦片分组保存采样坐标；仅用少量RAM缓冲，不创建大型空间索引。"""
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True,exist_ok=True)
        self.files = {}
        self.buffers = defaultdict(bytearray)
        self.counts = Counter()
        self.total = 0

    def add(self, index, lon, lat):
        name = tile_name(lon, lat)
        b = self.buffers[name]
        b.extend(RECORD.pack(index, lon, lat))
        self.counts[name] += 1
        self.total += 1
        if len(b) >= 1024*1024:
            self._flush(name)

    def _flush(self, name):
        buf = self.buffers[name]
        if not buf: return
        if name not in self.files:
            self.files[name] = (self.directory/name).open('wb')
        self.files[name].write(buf)
        buf.clear()

    def close(self):
        for name in list(self.buffers):
            self._flush(name)
        for f in self.files.values():
            f.close()
        self.files.clear()
        self.buffers.clear()


def process_region(region):
    print('\n'+'='*56,flush=True)
    print(f'开始：{region} 全量等距高程坡度修复',flush=True)
    DB = DB_DIR / f'{region}.sqlite'
    OUT = OUT_ROOT / region
    if not DB.is_file(): raise FileNotFoundError(f'新版SQLite缺失：{DB}')
    if OUT.exists():
        raise FileExistsError(f'{OUT}已存在，保护已有成果，不会覆盖。重跑时请先将旧输出自行归档。')
    n_expected,e_expected = EXPECTED[region]
    actual_sha = sha256(DB)
    if actual_sha != KNOWN_SHA[region]:
        msg = f'{region} SQLite哈希与2026-11-24核验版不同。\n实际: {actual_sha}\n记录: {KNOWN_SHA[region]}'
        if REQUIRE_KNOWN_DB_SHA: raise ValueError(msg + '\n确认已变更的内容及边编号后再手动设 REQUIRE_KNOWN_DB_SHA=False。')
        print('警告：', msg, flush=True)
    con = sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True)
    con.execute('PRAGMA query_only=ON')
    try:
        node_cols={r[1] for r in con.execute('PRAGMA table_info(nodes)')}
        edge_cols={r[1] for r in con.execute('PRAGMA table_info(edges)')}
        need_nodes={'node_id','lon','lat','elevation_m'}
        need_edges={'edge_order','from_node','to_node','geometry_wkt','length_m',
                    'elevation_gain_m','grade_pct'}
        if not need_nodes <= node_cols or not need_edges <= edge_cols:
            raise ValueError(f'数据库缺少字段：nodes {need_nodes-node_cols}，edges {need_edges-edge_cols}')
        nn=con.execute('SELECT COUNT(*) FROM nodes').fetchone()[0]
        ne=con.execute('SELECT COUNT(*) FROM edges').fetchone()[0]
        if (nn,ne)!=(n_expected,e_expected):
            raise ValueError(f'{region}规模不符：{nn:,}节点/{ne:,}边，预计{n_expected:,}/{e_expected:,}')
        node_ids_unique=con.execute('SELECT COUNT(DISTINCT node_id) FROM nodes').fetchone()[0]
        edge_orders=con.execute('SELECT MIN(edge_order),MAX(edge_order),COUNT(DISTINCT edge_order) FROM edges').fetchone()
        if node_ids_unique!=nn or edge_orders!=(0,ne-1,ne):
            raise ValueError('原节点ID或edge_order存在重复、缺失或未从0连续编号')
        print(f'输入SQLite：{DB}；节点{nn:,}，有向边{ne:,}',flush=True)
        disk = shutil.disk_usage(OUT_ROOT if OUT_ROOT.is_dir() else DEM_DIR)
        recommended = 4*1024**3 if region=='guangdong' else 800*1024**2
        if disk.free < recommended:
            raise OSError(f'{region} DEM采样与临时文件需要充足空间；当前剩余{disk.free/1024**3:.2f} GiB，建议至少{recommended/1024**3:.1f}GiB。')

        OUT_ROOT.mkdir(parents=True,exist_ok=True)
        stage=Path(tempfile.mkdtemp(prefix=f'.{region}_elevation_build_',dir=OUT_ROOT))
        try:
            work=stage/'_work'
            spool=TileSpool(work/'tile_requests')
            meta_file=work/'edge_meta.csv'
            dist_file=work/'sample_segment_distance.bin'
            work.mkdir(parents=True,exist_ok=True)
            sample_index=0
            print('[1/4] 流式展开全部节点及有向边，按DEM瓦片归档采样坐标...',flush=True)
            # 前nn个采样按node_id排序，用于生成节点高程CSV。
            with dist_file.open('wb') as fd:
                for nid,lon,lat in con.execute('SELECT node_id,lon,lat FROM nodes ORDER BY node_id'):
                    if not all(map(math.isfinite,(float(lon),float(lat)))):
                        raise ValueError(f'节点 {nid} 坐标非法：{lon},{lat}')
                    spool.add(sample_index,float(lon),float(lat))
                    fd.write(struct.pack('<f',0.0))
                    sample_index+=1
                invalid_geometry=degenerate_geometry=long2=interpolated2=0
                geo_len_mismatch=0
                with meta_file.open('w',encoding='utf-8',newline='') as fm:
                    writer=csv.writer(fm)
                    writer.writerow(['edge_order','sample_start','sample_count','length_m','geometry_length_m',
                                     'original_vertices','old_gain_m','pre_status'])
                    edges_seen=0
                    for eo,L,wkt,old_gain in con.execute(
                            'SELECT edge_order,length_m,geometry_wkt,elevation_gain_m '
                            'FROM edges ORDER BY edge_order'):
                        if eo!=edges_seen:
                            raise ValueError(f'边序号异常：预期{edges_seen}实际{eo}')
                        edges_seen+=1
                        L=float(L)
                        pts=parse_linestring(wkt)
                        begin=sample_index
                        status='ok'
                        rs=[]
                        segment_lengths=[]
                        geod_len=0.0
                        if len(pts)<2:
                            status='invalid_geometry';invalid_geometry+=1
                        else:
                            rs=resample_geodesic(pts,STEP_M)
                            segment_lengths=[GEOD.inv(a[0],a[1],b[0],b[1])[2]
                                             for a,b in zip(rs,rs[1:])]
                            geod_len=sum(segment_lengths)
                            if geod_len<0.001:
                                status='degenerate_geometry';degenerate_geometry+=1
                                rs=[]
                            if len(pts)==2 and L>100:
                                long2+=1
                                if len(rs)>2: interpolated2+=1
                        if abs(geod_len-L)>max(10.0,0.2*L):
                            geo_len_mismatch+=1
                        if status=='ok':
                            # 每个采样点保存其与前一个采样点的测地距离；重建局部坡度时不需重新解析几何。
                            lengths=[0.0]+segment_lengths
                            fd.write(np.asarray(lengths,dtype='<f4').tobytes())
                            for lon,lat in rs:
                                spool.add(sample_index,float(lon),float(lat))
                                sample_index+=1
                        writer.writerow([eo,begin,len(rs),L,round(geod_len,4),len(pts),
                                         '' if old_gain is None else old_gain,status])
                        if edges_seen%100000==0:
                            print(f'    已展开{edges_seen:,}/{ne:,}条边；采样坐标{sample_index:,}',flush=True)
                    if edges_seen!=ne:
                        raise AssertionError('全量边读取计数异常')
            spool.close()
            assert sample_index==spool.total
            assert dist_file.stat().st_size==sample_index*4
            tiles=sorted(spool.counts)
            missing=[name for name in tiles if not (DEM_DIR/name).is_file()]
            print(f'    共{sample_index:,}个采样位置；用到{len(tiles)}块DEM；待补瓦片{missing}',flush=True)
            if missing:
                raise FileNotFoundError('实际节点或道路采样点需要以下DEM瓦片，请补齐：'+', '.join(missing))
            # 输出全部采样请求，其中约43个瓦片请求文件，不存在全量DEM同时驻留RAM。
            print('[2/4] 每次只读取、平滑一块DEM，对该瓦片的所有采样点取高程...',flush=True)
            heights_path=work/'sample_elevations.f32'
            hmap=np.memmap(heights_path,dtype='<f4',mode='w+',shape=(sample_index,))
            for s in range(0,sample_index,500000):
                hmap[s:min(s+500000,sample_index)] = np.nan
            hmap.flush()
            dem_sources=[]
            for tile_no,name in enumerate(tiles,1):
                p=DEM_DIR/name
                tile=DemTile(p)
                grid=tile.box_mean(SMOOTH_RADIUS_PX) if SMOOTH_RADIUS_PX>0 else tile.data
                # 节点及插值点按1°瓦片划分。海岸/海洋无数据允许保留NaN并单独统计。
                if grid.shape!=(tile.height,tile.width):
                    raise ValueError(f'{name}平滑栅格尺寸不匹配')
                assigned=0
                dtype=np.dtype([('index','<u8'),('lon','<f8'),('lat','<f8')])
                with (work/'tile_requests'/name).open('rb') as f:
                    while True:
                        raw=f.read(CHUNK_RECORDS*RECORD.size)
                        if not raw: break
                        if len(raw)%RECORD.size:
                            raise ValueError(f'临时瓦片请求文件损坏：{name}')
                        records=np.frombuffer(raw,dtype=dtype)
                        lon=records['lon'];lat=records['lat']
                        w,s,e,n=tile.bbox()
                        if np.any((lon<w-0.001)|(lon>e+0.001)|(lat<s-0.001)|(lat>n+0.001)):
                            raise ValueError(f'{name}的地理范围与请求点不匹配')
                        zs=tile.elevation_batch_on(grid,lon,lat)
                        hmap[records['index']]=zs
                        assigned+=len(records)
                if assigned!=spool.counts[name]:
                    raise AssertionError(f'{name}采样数量不符')
                dem_sources.append({'tile':name,'sha256':sha256(p),'sample_positions':assigned})
                print(f'    {tile_no}/{len(tiles)} {name}：采样{assigned:,}个位置',flush=True)
                del grid,tile
                gc.collect()
            hmap.flush()
            distmap=np.memmap(dist_file,dtype='<f4',mode='r',shape=(sample_index,))
            print('[3/4] 按原node_id/edge_order生成CSV，核对缺失、爬升与质量标记...',flush=True)
            node_file=stage/'node_elevations_recomputed.csv'
            edge_file=stage/'edge_slopes_recomputed.csv'
            nodes_missing=0
            with node_file.open('w',encoding='utf-8-sig',newline='') as f:
                w=csv.writer(f)
                w.writerow(['node_id','elevation_m','quality_status'])
                for i,(nid,) in enumerate(con.execute('SELECT node_id FROM nodes ORDER BY node_id')):
                    z=hmap[i]
                    if math.isfinite(float(z)):
                        w.writerow([nid,round(float(z),1),'ok'])
                    else:
                        nodes_missing+=1
                        w.writerow([nid,'','missing_dem'])
            flags=Counter();statuses=Counter()
            changes=0; written=0; examples=[]
            with edge_file.open('w',encoding='utf-8-sig',newline='') as fout, \
                 meta_file.open('r',encoding='utf-8',newline='') as fin:
                w=csv.writer(fout)
                w.writerow(['edge_order','elevation_start_m','elevation_end_m','grade_pct',
                            'elevation_gain_m','elevation_loss_m','max_gradient_pct',
                            'grade_flagged','gain_flagged','sample_count','geometry_length_m',
                            'sampling_status','quality_flags'])
                for m in csv.DictReader(fin):
                    eo=int(m['edge_order']); begin=int(m['sample_start']); count=int(m['sample_count'])
                    L=float(m['length_m']);geo_len=float(m['geometry_length_m'])
                    old_gain=float(m['old_gain_m']) if m['old_gain_m'] else None
                    status=m['pre_status']; orig_pts=int(m['original_vertices'])
                    if status!='ok':
                        # 单独报告无法恢复几何的边，不能凭空填出真实累计爬升。
                        statuses[status]+=1
                        w.writerow([eo,'','','','','','','','',0,geo_len,status,status])
                        written+=1
                        continue
                    hs=np.asarray(hmap[begin:begin+count],dtype=np.float64)
                    if len(hs)<2 or not np.isfinite(hs).all():
                        statuses['missing_dem']+=1
                        w.writerow([eo,'','','','','','','','',count,geo_len,'missing_dem','missing_dem'])
                        written+=1
                        continue
                    delta=np.diff(hs)
                    gain=float(np.maximum(delta,0).sum());loss=float(np.maximum(-delta,0).sum())
                    net=float(hs[-1]-hs[0]);local_flags=[]
                    if abs(gain-loss-net)>0.002:
                        raise AssertionError(f'边{eo}累计爬升下降与净高差不守恒')
                    if L<MIN_GRADE_LENGTH_M:
                        grade=0.0;short_flag=1;local_flags.append('short_edge_grade_uncertain')
                    else:
                        raw_grade=net/L*100
                        grade=float(np.clip(raw_grade,-MAX_GRADE_PCT,MAX_GRADE_PCT))
                        short_flag=0
                        if abs(raw_grade)>MAX_GRADE_PCT:local_flags.append('net_grade_capped')
                    segment_dist=np.asarray(distmap[begin+1:begin+count],dtype=np.float64)
                    good=segment_dist>=MIN_SEGMENT_FOR_GRADIENT_M
                    raw_grad=float(np.max(np.abs(delta[good])/segment_dist[good])*100) if np.any(good) else 0.0
                    max_grad=min(raw_grad,MAX_GRADE_PCT)
                    if raw_grad>MAX_GRADE_PCT:local_flags.append('local_grade_capped')
                    gain_flag=int(L>1 and gain/(L/1000)>MAX_GAIN_PER_KM)
                    if gain_flag:local_flags.append('high_gain_density')
                    statuses['ok']+=1
                    for fl in local_flags:flags[fl]+=1
                    if old_gain is not None and abs(gain-old_gain)>0.1:changes+=1
                    if orig_pts==2 and L>100 and len(examples)<5:
                        examples.append((eo,round(L,1),orig_pts,count))
                    w.writerow([eo,round(float(hs[0]),1),round(float(hs[-1]),1),
                                round(grade,2),round(gain,1),round(loss,1),round(max_grad,2),
                                short_flag,gain_flag,count,round(geo_len,3),'ok',';'.join(local_flags)])
                    written+=1
                    if written%100000==0:
                        print(f'    已还原{written:,}/{ne:,}条边',flush=True)
            if written!=ne or interpolated2!=long2:
                raise AssertionError(f'结果数量或长边插点不一致：边{written}/{ne}；双顶点长边{interpolated2}/{long2}')
            # 再次流式检查CSV行数与边编号连续；不得静默漏行。
            for path,expected_count,field in [(node_file,nn,'node_id'),(edge_file,ne,'edge_order')]:
                with path.open('r',encoding='utf-8-sig',newline='') as f:
                    reader=csv.DictReader(f)
                    count_verify=0
                    for row in reader:
                        if field=='edge_order' and int(row[field])!=count_verify:
                            raise ValueError(f'输出CSV的edge_order不连续：{count_verify}')
                        count_verify+=1
                if count_verify!=expected_count:
                    raise ValueError(f'CSV复核行数不符：{path.name} {count_verify}/{expected_count}')
            print('[4/4] 写出验收报告，删除全部临时采样点文件...',flush=True)
            result='PASS' if nodes_missing==0 and statuses['ok']==ne else 'NEEDS_REVIEW'
            report={
                'region':region,'generated_at':datetime.now().isoformat(timespec='seconds'),
                'source_sqlite':str(DB),'source_sqlite_sha256':actual_sha,
                'result':result,'nodes_total':nn,'nodes_missing_dem':nodes_missing,
                'edges_total':ne,'edge_status_counts':dict(statuses),
                'quality_flag_counts':dict(flags),
                'long_two_vertex_edges':long2,
                'long_two_vertex_edges_now_interpolated':interpolated2,
                'edges_with_gain_change_over_0p1m_vs_current_db':changes,
                'geometry_length_large_difference_count':geo_len_mismatch,
                'two_vertex_sample_examples':examples,
                'sample_positions_total':sample_index,'dem_tiles_requested':len(tiles),
                'parameters':{'sample_interval_m':STEP_M,'smooth_radius_pixels':SMOOTH_RADIUS_PX,
                              'short_edge_length_m':MIN_GRADE_LENGTH_M,
                              'max_grade_pct':MAX_GRADE_PCT,
                              'max_gain_m_per_km':MAX_GAIN_PER_KM,
                              'min_local_segment_m':MIN_SEGMENT_FOR_GRADIENT_M,
                              'distance_method':'WGS84 geodesic along every LineString segment',
                              'dem_sampling':'nearest-grid-cell on 5x5 box mean'},
                'dem_sources':dem_sources,
                'output_files':{'node_elevations_recomputed.csv':sha256(node_file),
                                'edge_slopes_recomputed.csv':sha256(edge_file)},
                'limitations':[
                  '本轮只输出CSV和JSON，完全不修改源SQLite',
                  'DEM是约30米地表高程，不能等同桥隧实际路面高程',
                  '短于30米的边净坡度0仅为近似兜底，标记short_edge_grade_uncertain',
                  '坡度超过60%采用截断且保留标记；高爬升密度仅标记、不删除原始统计',
                  '无有效几何或DEM缺测时留下空字段，标记NEEDS_REVIEW，绝不造假',
                  'SQLite写回必须依据source_sqlite_sha256验证同一版道路编号与几何'
                ]}
            (stage/'elevation_recompute_validation.json').write_text(
                json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            # 不能将超过数百MB的临时采样请求提交给组员。
            del hmap,distmap
            gc.collect()
            shutil.rmtree(work)
            os.replace(stage,OUT)
            print(f'{region}完成：{result}，节点{nn:,}，边{ne:,}',flush=True)
            print('  两顶点长边修复：',interpolated2,'/',long2,flush=True)
            print('  原库累计爬升变化超过0.1m的边：',changes,flush=True)
            print('  无法计算的状态：',dict(statuses),flush=True)
            print('  质量标记：',dict(flags),flush=True)
            print('  成果目录：',OUT,flush=True)
        except Exception:
            shutil.rmtree(stage,ignore_errors=True)
            raise
    finally:
        con.close()


for region in REGIONS:
    process_region(region)
print('\n深圳市、广东省全量重采样流程结束。原SQLite均未修改。',flush=True)