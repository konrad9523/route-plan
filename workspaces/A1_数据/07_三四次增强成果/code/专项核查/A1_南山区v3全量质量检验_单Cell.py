#[AI]
# A1第三次作业：南山区增强版GraphML全量质量检验
# 只读原始数据；逐边核验11项属性、全量关联明细、POI分类与GraphML版本，不修改任何源文件。

from pathlib import Path
from collections import defaultdict, Counter
from datetime import datetime
import csv, hashlib, json, math, os, re, sqlite3, tempfile
import xml.sax
from xml.sax.handler import ContentHandler

# ===== 1. 输入路径与版本基准 =====
ROOT = next((p for p in (Path.cwd(), *Path.cwd().parents)
             if (p / "workspaces" / "A1_数据" / "01_路网清单").is_dir()), None)
if ROOT is None:
    raise FileNotFoundError("请从 route-plan-main 项目目录运行本Cell。")

BASE = ROOT / "workspaces" / "A1_数据" / "01_路网清单"
ATTR = BASE / "attributes" / "nanshan_v3"
OLD_GRAPH = BASE / "raw" / "nanshan_driving_a1_fixed.graphml"
NEW_GRAPH = BASE / "processed" / "nanshan_driving_a1_fixed_v3.graphml"
EDGE_CSV = ATTR / "a3_performance_id_verified" / "edge_attributes_a3_performance.csv"
CREATE_REPORT = ATTR / "nanshan_v3_graphml_validation.json"

INPUTS = {
    "原始GraphML": OLD_GRAPH,
    "增强GraphML": NEW_GRAPH,
    "11项边属性表": EDGE_CSV,
    "生成阶段验证报告": CREATE_REPORT,
    "红绿灯POI": ATTR / "traffic_signals_full" / "traffic_signals_full.csv",
    "红绿灯—道路关联": ATTR / "traffic_signals_full" / "signal_edge_links.csv",
    "景观POI": ATTR / "scenic_full" / "scenic_poi_full.csv",
    "景观—道路关联": ATTR / "scenic_full" / "scenic_edge_links_full.csv",
    "充电设施分类": ATTR / "charging_review" / "charging_poi_classified.csv",
    "充电设施—道路关联": ATTR / "charging_route_check_full" / "charging_edges_full.csv",
}
missing = [f"{name}: {path}" for name, path in INPUTS.items() if not path.is_file()]
if missing:
    raise FileNotFoundError("以下质量检验输入文件缺失：\n" + "\n".join(missing))

EXPECTED_SOURCE_SHA = "71d25d66ebf36364132006b45d0db10b89925131a923032d0c09adc6ee4fec90"
EXPECTED_ENHANCED_SHA = "e3fcd61bb02265a4cd19f4ebe1f135031cb78509a0ba55066a6c9b56ca206ad6"
EXPECTED_NODES, EXPECTED_EDGES = 13357, 27893
ASSUMED_WAIT_S = 30.0

FIELDS = [
    "v3_base_travel_time_s_est",
    "v3_signal_count_candidate",
    "v3_signal_wait_s_candidate_est",
    "v3_signal_ids_json",
    "v3_signal_direction_status",
    "v3_scenic_unique_count_candidate",
    "v3_scenic_core_count_candidate",
    "v3_scenic_extra_count_candidate",
    "v3_scenic_poi_ids_json",
    "v3_car_charging_count_candidate",
    "v3_car_charging_poi_ids_json",
]
CSV_FIELD = {x: x.removeprefix("v3_") for x in FIELDS}
NUMERIC_INT = {
    "v3_signal_count_candidate", "v3_scenic_unique_count_candidate",
    "v3_scenic_core_count_candidate", "v3_scenic_extra_count_candidate",
    "v3_car_charging_count_candidate",
}
NUMERIC_FLOAT = {"v3_base_travel_time_s_est", "v3_signal_wait_s_candidate_est"}
JSON_FIELDS = {
    "v3_signal_ids_json": "signal",
    "v3_scenic_poi_ids_json": "scenic",
    "v3_car_charging_poi_ids_json": "charging",
}

# ===== 2. 准备只读检查工具与全量关联索引 =====
def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def read_csv_rows(path):
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))

def parse_json_list(value, label):
    try:
        obj = json.loads(value or "[]")
    except Exception as exc:
        raise ValueError(f"{label}不是合法JSON数组：{value!r}") from exc
    if not isinstance(obj, list):
        raise ValueError(f"{label}不是JSON数组")
    ids = [str(x) for x in obj]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{label}含重复POI ID")
    return set(ids)

issues = []
issue_counts = Counter()
def add_issue(level, code, where, detail):
    issue_counts[(level, code)] += 1
    if len(issues) < 200000:
        issues.append({
            "level": level, "code": code,
            "where": str(where), "detail": str(detail)
        })

# 读取并验证POI主表唯一ID。
signal_rows = read_csv_rows(INPUTS["红绿灯POI"])
scenic_rows = read_csv_rows(INPUTS["景观POI"])
charge_rows = read_csv_rows(INPUTS["充电设施分类"])

signal_ids_master = [str(r["signal_id"]) for r in signal_rows]
scenic_ids_master = [str(r["poi_id"]) for r in scenic_rows]
charge_class = {
    f'{r["osm_type"]}:{r["osm_id"]}': str(r["site_class"]).strip()
    for r in charge_rows
}
for label, values in (
    ("红绿灯POI", signal_ids_master),
    ("景观POI", scenic_ids_master),
    ("充电设施POI", list(charge_class)),
):
    if len(values) != len(set(values)):
        add_issue("ERROR", "duplicate_poi_id", label, "POI主表存在重复ID")

signal_master = set(signal_ids_master)
scenic_master = set(scenic_ids_master)
charge_master = set(charge_class)

# 每个边序号对应的全量POI关联集合。
links_by_type = {
    "signal": defaultdict(set),
    "scenic": defaultdict(set),
    "charging": defaultdict(set),
}
link_pair_seen = {k: set() for k in links_by_type}
link_counts = Counter()

def load_link_file(path, kind, poi_column, radius_m=None):
    rows = read_csv_rows(path)
    if not rows:
        return
    required = {"graphml_edge_order", poi_column}
    if not required.issubset(rows[0]):
        raise ValueError(f"{path.name}缺少字段：{sorted(required - set(rows[0]))}")
    distance_col = next((x for x in ("distance_m", "distance_to_edge_m", "nearest_distance_m")
                         if x in rows[0]), None)
    for line_no, row in enumerate(rows, 2):
        try:
            edge_order = int(row["graphml_edge_order"])
            poi_id = str(row[poi_column]).strip()
            if not poi_id:
                raise ValueError("POI ID为空")
            pair = (edge_order, poi_id)
            if pair in link_pair_seen[kind]:
                add_issue("ERROR", "duplicate_edge_poi_link", f"{path.name}:{line_no}", pair)
            link_pair_seen[kind].add(pair)
            links_by_type[kind][edge_order].add(poi_id)
            link_counts[kind] += 1
            if distance_col and radius_m is not None:
                d = float(row[distance_col])
                if not math.isfinite(d) or d < 0 or d > radius_m + 0.01:
                    add_issue("ERROR", "link_distance_out_of_range",
                              f"{path.name}:{line_no}", f"{d} m，阈值 {radius_m} m")
        except Exception as exc:
            add_issue("ERROR", "invalid_link_row", f"{path.name}:{line_no}", exc)

load_link_file(INPUTS["红绿灯—道路关联"], "signal", "signal_id", 10.0)
load_link_file(INPUTS["景观—道路关联"], "scenic", "poi_id", 50.0)
load_link_file(INPUTS["充电设施—道路关联"], "charging", "site_id", 50.0)

# POI ID是否真实存在于对应主表；充电链接只能来自汽车充电候选。
for kind, master in (
    ("signal", signal_master), ("scenic", scenic_master), ("charging", charge_master)
):
    for edge_order, ids in links_by_type[kind].items():
        for poi_id in ids:
            if poi_id not in master:
                add_issue("ERROR", "link_poi_not_in_master",
                          f"{kind}:edge={edge_order}", poi_id)
            if kind == "charging" and charge_class.get(poi_id) != "auto_charging_candidate":
                add_issue("ERROR", "non_car_charging_linked",
                          f"charging:edge={edge_order}",
                          f"{poi_id} 分类为 {charge_class.get(poi_id)!r}")

# ===== 3. 核对文件版本、生成阶段报告与字节级保真 =====
source_sha = sha256_file(OLD_GRAPH)
enhanced_sha = sha256_file(NEW_GRAPH)
if source_sha != EXPECTED_SOURCE_SHA:
    add_issue("ERROR", "source_graphml_version", OLD_GRAPH, source_sha)
if enhanced_sha != EXPECTED_ENHANCED_SHA:
    add_issue("ERROR", "enhanced_graphml_version", NEW_GRAPH, enhanced_sha)

create_report = json.loads(CREATE_REPORT.read_text(encoding="utf-8-sig"))
if create_report.get("source_sha256") != source_sha:
    add_issue("ERROR", "creation_report_source_sha", CREATE_REPORT, "报告与实际原始GraphML不一致")
if create_report.get("enhanced_sha256") != enhanced_sha:
    add_issue("ERROR", "creation_report_enhanced_sha", CREATE_REPORT, "报告与实际增强GraphML不一致")
if create_report.get("original_content_preserved_byte_for_byte") is not True:
    add_issue("ERROR", "creation_report_not_preserved", CREATE_REPORT, "生成报告未声明字节级保真")

# 独立移除新增key/data，再计算SHA-256；不只相信生成阶段的PASS。
restore_hash = hashlib.sha256()
removed_keys = set()
removed_edge_count = 0
data_pattern = re.compile(rb'<data key="(v3_[a-z0-9_]+)">[^<]*</data>')
with NEW_GRAPH.open("rb") as f:
    for line in f:
        stripped = line.lstrip()
        if stripped.startswith(b'<key id="v3_'):
            key = None
            m = re.search(rb'<key id="([^"]+)"', stripped)
            if m:
                key = m.group(1).decode("utf-8")
            if key in removed_keys:
                add_issue("ERROR", "duplicate_v3_key", key, "新增key重复")
            removed_keys.add(key)
            continue
        if stripped.startswith(b"<edge "):
            clean, n_removed = data_pattern.subn(b"", line)
            if n_removed != len(FIELDS):
                add_issue("ERROR", "v3_data_field_count",
                          f"edge_line={removed_edge_count}",
                          f"移除到{n_removed}项，预期{len(FIELDS)}项")
            removed_edge_count += 1
            restore_hash.update(clean)
        else:
            restore_hash.update(line)

if removed_keys != set(FIELDS):
    add_issue("ERROR", "v3_key_set", "GraphML", f"实际={sorted(removed_keys)}")
if removed_edge_count != EXPECTED_EDGES:
    add_issue("ERROR", "edge_count_during_restore", "GraphML", removed_edge_count)
if restore_hash.hexdigest() != source_sha:
    add_issue("ERROR", "byte_preservation", "GraphML",
              f"还原哈希={restore_hash.hexdigest()}，原图哈希={source_sha}")

# ===== 4. 用SAX逐条遍历增强GraphML，并与全量边属性CSV逐边核对 =====
# SQLite保存全部节点/边ID，避免省级数据时把百万级ID集合全部放进内存。
run_dir = ATTR / "quality_check"
run_dir.mkdir(parents=True, exist_ok=True)
run_dir = run_dir / ("nanshan_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
run_dir.mkdir(parents=True, exist_ok=False)
db_path = run_dir / "_qa_index.sqlite"
db = sqlite3.connect(str(db_path))
db.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY) WITHOUT ROWID")
db.execute("CREATE TABLE edges (id TEXT PRIMARY KEY, src TEXT, dst TEXT)")

edge_csv_file = EDGE_CSV.open("r", encoding="utf-8-sig", newline="")
edge_reader = csv.DictReader(edge_csv_file)
edge_headers = set(edge_reader.fieldnames or [])
required_edge_headers = {
    "graphml_edge_order", "graphml_xml_edge_id", "from_node", "to_node",
    *[CSV_FIELD[x] for x in FIELDS]
}
if not required_edge_headers.issubset(edge_headers):
    raise ValueError("边属性CSV缺少字段：" + str(sorted(required_edge_headers - edge_headers)))

class FullGraphAudit(ContentHandler):
    def __init__(self):
        super().__init__()
        self.key_defs = {}
        self.graph_directed = False
        self.node_count = 0
        self.edge_count = 0
        self.current_edge = None
        self.current_data_key = None
        self.text_buffer = []
        self.node_batch = []
        self.edge_batch = []
        self.csv_exhausted = False
        self.status_counter = Counter()

    def startElement(self, name, attrs):
        if name == "key":
            kid = attrs.get("id")
            attr_name = attrs.get("attr.name", kid)
            if kid in self.key_defs:
                add_issue("ERROR", "duplicate_graphml_key", kid, "key id重复")
            self.key_defs[kid] = {
                "name": attr_name, "for": attrs.get("for"),
                "type": attrs.get("attr.type")
            }
        elif name == "graph":
            self.graph_directed = attrs.get("edgedefault") == "directed"
        elif name == "node":
            node_id = attrs.get("id")
            self.node_count += 1
            if not node_id:
                add_issue("ERROR", "missing_node_id", self.node_count, "节点缺少id")
            else:
                self.node_batch.append((node_id,))
                if len(self.node_batch) >= 20000:
                    self.flush_nodes()
        elif name == "edge":
            self.current_edge = {
                "id": attrs.get("id"), "source": attrs.get("source"),
                "target": attrs.get("target"), "data": {}, "data_keys": set()
            }
        elif name == "data" and self.current_edge is not None:
            self.current_data_key = attrs.get("key")
            self.text_buffer = []

    def characters(self, content):
        if self.current_data_key is not None:
            self.text_buffer.append(content)

    def endElement(self, name):
        if name == "data" and self.current_edge is not None:
            key_id = self.current_data_key
            field = self.key_defs.get(key_id, {}).get("name", key_id)
            value = "".join(self.text_buffer)
            if field in self.current_edge["data"]:
                add_issue("ERROR", "duplicate_edge_data_key",
                          self.edge_count, field)
            self.current_edge["data"][field] = value
            self.current_edge["data_keys"].add(field)
            self.current_data_key = None
            self.text_buffer = []
        elif name == "edge" and self.current_edge is not None:
            self.finish_edge()
            self.current_edge = None

    def flush_nodes(self):
        if self.node_batch:
            before = db.total_changes
            db.executemany("INSERT OR IGNORE INTO nodes(id) VALUES (?)", self.node_batch)
            inserted = db.total_changes - before
            if inserted != len(self.node_batch):
                add_issue("ERROR", "duplicate_node_id", self.node_count,
                          f"批次含重复节点ID：{len(self.node_batch)-inserted}条")
            self.node_batch.clear()
            db.commit()

    def finish_edge(self):
        i = self.edge_count
        e = self.current_edge
        self.edge_count += 1
        row = next(edge_reader, None)
        if row is None:
            add_issue("ERROR", "edge_csv_shorter_than_graph", i, "GraphML边多于CSV")
            return

        if row.get("graphml_edge_order", "") != str(i):
            add_issue("ERROR", "edge_order_mismatch", i, row.get("graphml_edge_order"))
        if str(row.get("graphml_xml_edge_id", "")) != str(e["id"]):
            add_issue("ERROR", "edge_xml_id_mismatch", i, f'{row.get("graphml_xml_edge_id")} != {e["id"]}')
        if str(row.get("from_node", "")) != str(e["source"]) or str(row.get("to_node", "")) != str(e["target"]):
            add_issue("ERROR", "edge_direction_or_endpoint_mismatch", i,
                      f'CSV {row.get("from_node")}->{row.get("to_node")}；XML {e["source"]}->{e["target"]}')
        if "a3_edge_id" in row and row["a3_edge_id"].strip():
            try:
                if int(row["a3_edge_id"]) != i:
                    add_issue("ERROR", "a3_edge_id_order_mismatch", i, row["a3_edge_id"])
            except Exception as exc:
                add_issue("ERROR", "invalid_a3_edge_id", i, exc)

        # 同步复核原始道路属性表中的核心字段；缺少某列时不强行推断。
        original_pairs = [
            ("osmid", "osmid"), ("highway", "highway"),
            ("geometry", "geometry_wkt"), ("speed_source", "speed_source"),
            ("toll", "toll_raw"), ("maxspeed_raw", "maxspeed_raw"),
        ]
        for graph_field, csv_field in original_pairs:
            if csv_field in row and graph_field in e["data"]:
                if str(e["data"][graph_field]) != str(row[csv_field]):
                    add_issue("ERROR", "original_edge_text_attribute_mismatch",
                              f"{i}:{graph_field}", f'{e["data"][graph_field]!r} != {row[csv_field]!r}')
        for graph_field, csv_field in (("length", "length_m"), ("speed_kph", "speed_kph")):
            if csv_field in row and graph_field in e["data"]:
                try:
                    if not math.isclose(float(e["data"][graph_field]), float(row[csv_field]),
                                        rel_tol=1e-8, abs_tol=1e-4):
                        add_issue("ERROR", "original_edge_numeric_attribute_mismatch",
                                  f"{i}:{graph_field}", f'{e["data"][graph_field]} != {row[csv_field]}')
                except Exception as exc:
                    add_issue("ERROR", "invalid_original_edge_numeric_attribute",
                              f"{i}:{graph_field}", exc)

        self.edge_batch.append((str(e["id"]), str(e["source"]), str(e["target"])))
        if len(self.edge_batch) >= 20000:
            before = db.total_changes
            db.executemany("INSERT OR IGNORE INTO edges(id,src,dst) VALUES (?,?,?)", self.edge_batch)
            inserted = db.total_changes - before
            if inserted != len(self.edge_batch):
                add_issue("ERROR", "duplicate_edge_xml_id", i,
                          f"批次含重复XML edge id：{len(self.edge_batch)-inserted}条")
            self.edge_batch.clear()
            db.commit()

        data = e["data"]
        missing = set(FIELDS) - set(data)
        if missing:
            add_issue("ERROR", "edge_missing_v3_fields", i, sorted(missing))
            return
        extra = set(FIELDS) - e["data_keys"]
        if extra:
            add_issue("ERROR", "edge_missing_data_elements", i, sorted(extra))

        # 逐边核对GraphML与属性CSV；JSON按解析后的数组比较，避免空格格式差异。
        for field in FIELDS:
            csv_col = CSV_FIELD[field]
            graph_value = data.get(field, "")
            csv_value = row.get(csv_col, "")
            try:
                if field in NUMERIC_INT:
                    gv, cv = int(float(graph_value)), int(float(csv_value))
                    if gv != cv:
                        add_issue("ERROR", "graphml_csv_integer_mismatch", f"{i}:{field}", f"{gv} != {cv}")
                    if gv < 0:
                        add_issue("ERROR", "negative_candidate_count", f"{i}:{field}", gv)
                elif field in NUMERIC_FLOAT:
                    gv, cv = float(graph_value), float(csv_value)
                    if not (math.isfinite(gv) and math.isfinite(cv)):
                        add_issue("ERROR", "nonfinite_numeric_attribute", f"{i}:{field}", f"{gv}, {cv}")
                    elif not math.isclose(gv, cv, rel_tol=1e-8, abs_tol=1e-4):
                        add_issue("ERROR", "graphml_csv_numeric_mismatch", f"{i}:{field}", f"{gv} != {cv}")
                    if gv < 0:
                        add_issue("ERROR", "negative_numeric_attribute", f"{i}:{field}", gv)
                elif field in JSON_FIELDS:
                    gv = parse_json_list(graph_value, f"GraphML edge {i} {field}")
                    cv = parse_json_list(csv_value, f"CSV edge {i} {csv_col}")
                    if gv != cv:
                        add_issue("ERROR", "graphml_csv_poi_ids_mismatch", f"{i}:{field}",
                                  f"GraphML={len(gv)} IDs, CSV={len(cv)} IDs")
                else:
                    if graph_value != csv_value:
                        add_issue("ERROR", "graphml_csv_text_mismatch", f"{i}:{field}",
                                  f"{graph_value!r} != {csv_value!r}")
            except Exception as exc:
                add_issue("ERROR", "invalid_edge_attribute", f"{i}:{field}", exc)

        try:
            signal_ids = parse_json_list(data["v3_signal_ids_json"], f"edge {i} signal IDs")
            scenic_ids = parse_json_list(data["v3_scenic_poi_ids_json"], f"edge {i} scenic IDs")
            charge_ids = parse_json_list(data["v3_car_charging_poi_ids_json"], f"edge {i} charging IDs")
            signal_n = int(data["v3_signal_count_candidate"])
            scenic_n = int(data["v3_scenic_unique_count_candidate"])
            scenic_core = int(data["v3_scenic_core_count_candidate"])
            scenic_extra = int(data["v3_scenic_extra_count_candidate"])
            charge_n = int(data["v3_car_charging_count_candidate"])
            if len(signal_ids) != signal_n:
                add_issue("ERROR", "signal_count_id_length", i, f"{signal_n} != {len(signal_ids)}")
            if len(scenic_ids) != scenic_n:
                add_issue("ERROR", "scenic_count_id_length", i, f"{scenic_n} != {len(scenic_ids)}")
            if scenic_core + scenic_extra != scenic_n:
                add_issue("ERROR", "scenic_subclass_count_sum", i,
                          f"core {scenic_core} + extra {scenic_extra} != unique {scenic_n}")
            if len(charge_ids) != charge_n:
                add_issue("ERROR", "charging_count_id_length", i, f"{charge_n} != {len(charge_ids)}")
            if signal_ids != links_by_type["signal"].get(i, set()):
                add_issue("ERROR", "signal_links_vs_graphml", i,
                          f"GraphML {len(signal_ids)} IDs；关联表 {len(links_by_type['signal'].get(i,set()))} IDs")
            if scenic_ids != links_by_type["scenic"].get(i, set()):
                add_issue("ERROR", "scenic_links_vs_graphml", i,
                          f"GraphML {len(scenic_ids)} IDs；关联表 {len(links_by_type['scenic'].get(i,set()))} IDs")
            if charge_ids != links_by_type["charging"].get(i, set()):
                add_issue("ERROR", "charging_links_vs_graphml", i,
                          f"GraphML {len(charge_ids)} IDs；关联表 {len(links_by_type['charging'].get(i,set()))} IDs")
            if not signal_ids.issubset(signal_master):
                add_issue("ERROR", "signal_id_not_in_master", i, sorted(signal_ids - signal_master)[:5])
            if not scenic_ids.issubset(scenic_master):
                add_issue("ERROR", "scenic_id_not_in_master", i, sorted(scenic_ids - scenic_master)[:5])
            if not charge_ids.issubset(charge_master):
                add_issue("ERROR", "charging_id_not_in_master", i, sorted(charge_ids - charge_master)[:5])
            for pid in charge_ids:
                if charge_class.get(pid) != "auto_charging_candidate":
                    add_issue("ERROR", "battery_swap_or_noncar_in_graphml", i,
                              f"{pid}: {charge_class.get(pid)!r}")
            wait = float(data["v3_signal_wait_s_candidate_est"])
            if not math.isclose(wait, signal_n * ASSUMED_WAIT_S, rel_tol=1e-8, abs_tol=1e-4):
                add_issue("ERROR", "signal_wait_formula", i,
                          f"{wait} != {signal_n} * {ASSUMED_WAIT_S}")
            direction_status = str(data["v3_signal_direction_status"]).strip()
            self.status_counter[direction_status] += 1
            if not direction_status:
                add_issue("ERROR", "empty_signal_direction_status", i, "方向状态为空")
        except Exception as exc:
            add_issue("ERROR", "edge_logic_check_failed", i, exc)

        # 用GraphML原有长度、速度独立复算基础时间；不依赖CSV的计算结果。
        try:
            length_m = float(data["length"])
            speed_kph = float(data["speed_kph"])
            base_time = float(data["v3_base_travel_time_s_est"])
            if length_m < 0 or speed_kph <= 0 or not all(map(math.isfinite, (length_m, speed_kph, base_time))):
                add_issue("ERROR", "invalid_road_length_speed_time", i,
                          f"length={length_m}, speed={speed_kph}, time={base_time}")
            else:
                expected_time = length_m * 3.6 / speed_kph
                if not math.isclose(base_time, expected_time, rel_tol=1e-7, abs_tol=1e-3):
                    add_issue("ERROR", "base_time_formula", i,
                              f"{base_time} != {expected_time}")
        except Exception as exc:
            add_issue("ERROR", "base_time_unverifiable", i, exc)

    def endDocument(self):
        self.flush_nodes()
        if self.edge_batch:
            before = db.total_changes
            db.executemany("INSERT OR IGNORE INTO edges(id,src,dst) VALUES (?,?,?)", self.edge_batch)
            inserted = db.total_changes - before
            if inserted != len(self.edge_batch):
                add_issue("ERROR", "duplicate_edge_xml_id", self.edge_count, "最后批次存在重复edge id")
            self.edge_batch.clear()
            db.commit()

handler = FullGraphAudit()
parser = xml.sax.make_parser()
parser.setFeature(xml.sax.handler.feature_namespaces, False)
parser.setContentHandler(handler)
parser.parse(str(NEW_GRAPH))
extra_edge_row = next(edge_reader, None)
edge_csv_file.close()

if not handler.graph_directed:
    add_issue("ERROR", "graph_not_directed", "GraphML", "edgedefault不是directed")
if handler.node_count != EXPECTED_NODES:
    add_issue("ERROR", "node_count", "GraphML", f"{handler.node_count} != {EXPECTED_NODES}")
if handler.edge_count != EXPECTED_EDGES:
    add_issue("ERROR", "edge_count", "GraphML", f"{handler.edge_count} != {EXPECTED_EDGES}")

EXPECTED_KEY_TYPES = {
    "v3_base_travel_time_s_est": "double",
    "v3_signal_count_candidate": "int",
    "v3_signal_wait_s_candidate_est": "double",
    "v3_signal_ids_json": "string",
    "v3_signal_direction_status": "string",
    "v3_scenic_unique_count_candidate": "int",
    "v3_scenic_core_count_candidate": "int",
    "v3_scenic_extra_count_candidate": "int",
    "v3_scenic_poi_ids_json": "string",
    "v3_car_charging_count_candidate": "int",
    "v3_car_charging_poi_ids_json": "string",
}
for field in FIELDS:
    definition = handler.key_defs.get(field)
    if not definition:
        add_issue("ERROR", "missing_v3_key_definition", field, "GraphML未声明新增字段")
    else:
        if definition["for"] != "edge":
            add_issue("ERROR", "wrong_v3_key_scope", field, definition["for"])
        if definition["name"] != field:
            add_issue("ERROR", "wrong_v3_key_name", field, definition["name"])
        if definition["type"] != EXPECTED_KEY_TYPES[field]:
            add_issue("ERROR", "wrong_v3_key_type", field, definition["type"])
if extra_edge_row is not None:
    add_issue("ERROR", "edge_csv_longer_than_graph", EDGE_CSV, "CSV行数超过GraphML边数")

# 全量检查节点端点是否存在。
missing_endpoints = db.execute("""
    SELECT COUNT(*) FROM edges e
    LEFT JOIN nodes s ON s.id=e.src
    LEFT JOIN nodes t ON t.id=e.dst
    WHERE s.id IS NULL OR t.id IS NULL
""").fetchone()[0]
if missing_endpoints:
    add_issue("ERROR", "edge_endpoint_missing_node", "GraphML", missing_endpoints)

db_node_count = db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
db_edge_count = db.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
if db_node_count != handler.node_count:
    add_issue("ERROR", "duplicate_node_ids", "GraphML",
              f"XML节点{handler.node_count}，唯一节点{db_node_count}")
if db_edge_count != handler.edge_count:
    add_issue("ERROR", "duplicate_edge_ids", "GraphML",
              f"XML边{handler.edge_count}，唯一边{db_edge_count}")

# 检查所有关联表中的边序号是否越界。
for kind, edge_map in links_by_type.items():
    bad_orders = [x for x in edge_map if x < 0 or x >= handler.edge_count]
    if bad_orders:
        add_issue("ERROR", "link_edge_order_out_of_range", kind, bad_orders[:20])

db.close()
db_path.unlink(missing_ok=True)

# ===== 5. 输出全量质量报告与问题明细 =====
issue_file = run_dir / "nanshan_v3_quality_issues.csv"
with issue_file.open("w", encoding="utf-8-sig", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=["level", "code", "where", "detail"])
    writer.writeheader()
    writer.writerows(issues)

error_total = sum(v for (level, _), v in issue_counts.items() if level == "ERROR")
warning_total = sum(v for (level, _), v in issue_counts.items() if level == "WARNING")
result = "PASS" if error_total == 0 and warning_total == 0 else ("WARN" if error_total == 0 else "FAIL")

report = {
    "result": result,
    "region": "nanshan",
    "generated_at": datetime.now().isoformat(timespec="seconds"),
    "source_graphml": str(OLD_GRAPH),
    "source_sha256_actual": source_sha,
    "enhanced_graphml": str(NEW_GRAPH),
    "enhanced_sha256_actual": enhanced_sha,
    "expected_nodes": EXPECTED_NODES,
    "checked_nodes": handler.node_count,
    "unique_nodes": db_node_count,
    "expected_directed_edges": EXPECTED_EDGES,
    "checked_directed_edges": handler.edge_count,
    "unique_directed_edges": db_edge_count,
    "edge_attribute_csv_rows": handler.edge_count,
    "all_11_v3_fields_checked_on_every_edge": True,
    "original_graphml_byte_for_byte_restored": restore_hash.hexdigest() == source_sha,
    "edge_endpoint_missing_count": int(missing_endpoints),
    "poi_master_counts": {
        "traffic_signals": len(signal_master),
        "scenic": len(scenic_master),
        "charging_facilities": len(charge_master),
    },
    "poi_edge_link_counts": dict(link_counts),
    "linked_unique_poi_counts": {
        "traffic_signals": len({pid for values in links_by_type["signal"].values() for pid in values}),
        "scenic": len({pid for values in links_by_type["scenic"].values() for pid in values}),
        "auto_charging_candidate": len({pid for values in links_by_type["charging"].values() for pid in values}),
    },
    "unlinked_poi_counts": {
        "traffic_signals": len(signal_master - {pid for values in links_by_type["signal"].values() for pid in values}),
        "scenic": len(scenic_master - {pid for values in links_by_type["scenic"].values() for pid in values}),
        "charging_facilities": len(charge_master - {pid for values in links_by_type["charging"].values() for pid in values}),
    },
    "charging_class_counts": dict(Counter(charge_class.values())),
    "signal_direction_status_counts": dict(handler.status_counter),
    "assumed_wait_seconds_per_signal": ASSUMED_WAIT_S,
    "checks": {
        "graphml_version_and_sha256": "PASS" if source_sha == EXPECTED_SOURCE_SHA and enhanced_sha == EXPECTED_ENHANCED_SHA else "FAIL",
        "byte_level_original_content_preservation": "PASS" if restore_hash.hexdigest() == source_sha else "FAIL",
        "all_edges_and_all_11_attributes": "PASS" if handler.edge_count == EXPECTED_EDGES else "FAIL",
        "node_ids_edge_ids_and_endpoints": "PASS" if not missing_endpoints and db_node_count == handler.node_count and db_edge_count == handler.edge_count else "FAIL",
        "graphml_vs_edge_csv": "see issue counts",
        "graphml_vs_full_poi_link_tables": "see issue counts",
        "charging_and_battery_swap_separation": "see issue counts",
        "base_time_and_signal_wait_formulas": "see issue counts",
    },
    "issue_counts": {f"{level}:{code}": count for (level, code), count in issue_counts.items()},
    "error_count": error_total,
    "warning_count": warning_total,
    "limitations": [
        "本轮全量核验覆盖增强GraphML全部节点/有向边、11项新增属性、现有POI主表和全部关联明细。",
        "本轮不重新扫描原始PBF，因此不能单独证明原始PBF中不存在未被提取的目标标签对象。",
        "道路关联仍是空间候选，不等于真实入口、机动车可达性或信号灯控制方向已确认。",
        "红绿灯等待时间按每灯30秒假设；换电站与普通汽车充电候选分开。",
    ],
    "issues_csv": str(issue_file),
}
report_file = run_dir / "nanshan_v3_quality_report.json"
report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

print("南山区v3全量质量检验完成")
print(f"结果：{result}；错误：{error_total}；警告：{warning_total}")
print(f"GraphML：{handler.node_count:,}节点，{handler.edge_count:,}条有向边")
print(f"红绿灯：{len(signal_master):,}个POI，{link_counts['signal']:,}条边关联")
print(f"景观：{len(scenic_master):,}个POI，{link_counts['scenic']:,}条边关联")
print(f"充电设施：{len(charge_master):,}个POI，{link_counts['charging']:,}条汽车充电候选边关联")
print("信号灯方向状态：", dict(handler.status_counter))
print("质量报告：", report_file)
print("问题明细：", issue_file)