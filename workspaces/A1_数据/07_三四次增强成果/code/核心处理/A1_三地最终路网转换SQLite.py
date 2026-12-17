#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# [AI] A1 最终三尺度路网与配套POI数据 -> SQLite
# 用法：python A1_三地最终路网转换SQLite.py --region all
# 只读原 GraphML/CSV；分别创建 nanshan.sqlite、shenzhen.sqlite、guangdong.sqlite。
# 流式 SAX + CSV 批量入库，不使用 NetworkX，不一次加载整张图。
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import time
import xml.sax
from collections import Counter
from pathlib import Path
from xml.sax.handler import ContentHandler

BASE_SUBPATH = Path("workspaces") / "A1_数据" / "01_路网清单"
EXPECTED = {
    "nanshan": {
        "nodes": 13357, "edges": 27893,
        "sha256": "3e47787e9ff881fef7a5d876906b9ca447e0a174b331d586c72e1cadcbc73d71",
    },
    "shenzhen": {
        "nodes": 85709, "edges": 176971,
        "sha256": "e2cce8a4ba70420a7e67c7da9bd6851970ea24fca14ae27e50afd1afdc561bd0",
    },
    "guangdong": {
        "nodes": 1072749, "edges": 2302459,
        "sha256": "01d037f95739bab98a80f7a9d6347e5633cef988fb5d9311941ce63f4c74f061",
    },
}
V3_FIELDS = [
    "v3_base_travel_time_s_est", "v3_signal_count_candidate",
    "v3_signal_wait_s_candidate_est", "v3_signal_ids_json",
    "v3_signal_direction_status", "v3_scenic_unique_count_candidate",
    "v3_scenic_core_count_candidate", "v3_scenic_extra_count_candidate",
    "v3_scenic_poi_ids_json", "v3_car_charging_count_candidate",
    "v3_car_charging_poi_ids_json",
]
BASE_FIELDS = [
    "osmid", "highway", "name", "length", "speed_kph",
    "speed_source", "maxspeed_raw", "toll", "geometry",
]
BUILTIN_FIELDS = set(BASE_FIELDS + V3_FIELDS)
BATCH = 10000


def find_base(project_arg: str | None) -> Path:
    seeds = ([Path(project_arg).expanduser().resolve()] if project_arg
             else [Path.cwd(), Path(__file__).resolve().parent])
    for seed in seeds:
        for parent in (seed, *seed.parents):
            target = parent / BASE_SUBPATH
            if target.is_dir():
                return target
            # 允许直接传入 01_路网清单 目录
            if parent.name == "01_路网清单" and (parent / "processed").is_dir():
                return parent
    raise FileNotFoundError(
        "找不到项目数据目录 workspaces/A1_数据/01_路网清单。"
        " 请把脚本放在 route-plan-main 根目录运行，或传入 --project <项目路径>。"
    )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def num_float(value: str | None, field: str) -> float:
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"{field}不是有效数字：{value!r}")
    if not math.isfinite(result):
        raise ValueError(f"{field}不是有限数字：{value!r}")
    return result


def num_int(value: str | None, field: str) -> int:
    try:
        result = int(value)
    except (ValueError, TypeError):
        raise ValueError(f"{field}不是整数：{value!r}")
    return result


def qident(s: str) -> str:
    if not s or "\0" in s:
        raise ValueError(f"非法SQLite标识符：{s!r}")
    return '"' + s.replace('"', '""') + '"'


def create_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE graphml_keys (
        key_id TEXT PRIMARY KEY, scope TEXT, attr_name TEXT NOT NULL,
        attr_type TEXT, default_text TEXT
    );
    CREATE TABLE nodes (
        node_id TEXT PRIMARY KEY, lon REAL NOT NULL, lat REAL NOT NULL,
        extra_attrs_json TEXT NOT NULL
    );
    CREATE TABLE edges (
        edge_order INTEGER PRIMARY KEY,
        edge_id TEXT NOT NULL,
        from_node TEXT NOT NULL,
        to_node TEXT NOT NULL,
        osmid TEXT, highway TEXT, name TEXT,
        length_m REAL, speed_kph REAL,
        speed_source TEXT, maxspeed_raw TEXT, toll TEXT, geometry_wkt TEXT,
        v3_base_travel_time_s_est REAL,
        v3_signal_count_candidate INTEGER,
        v3_signal_wait_s_candidate_est REAL,
        v3_signal_ids_json TEXT,
        v3_signal_direction_status TEXT,
        v3_scenic_unique_count_candidate INTEGER,
        v3_scenic_core_count_candidate INTEGER,
        v3_scenic_extra_count_candidate INTEGER,
        v3_scenic_poi_ids_json TEXT,
        v3_car_charging_count_candidate INTEGER,
        v3_car_charging_poi_ids_json TEXT,
        extra_attrs_json TEXT NOT NULL
    );
    CREATE TABLE source_files (
        table_name TEXT PRIMARY KEY,
        source_relative_path TEXT NOT NULL,
        source_bytes INTEGER NOT NULL,
        source_sha256 TEXT NOT NULL,
        rows_imported INTEGER NOT NULL,
        required INTEGER NOT NULL
    );
    CREATE TABLE json_documents (
        doc_name TEXT PRIMARY KEY,
        source_relative_path TEXT NOT NULL,
        content_json TEXT NOT NULL
    );
    """)


class SAXGraphImporter(ContentHandler):
    """适用于项目现有 GraphML：XML key + node/edge/data，逐元素批量入库。"""
    NODE_INSERT = "INSERT INTO nodes VALUES (?,?,?,?)"
    EDGE_INSERT = "INSERT INTO edges VALUES (" + ",".join(["?"] * 25) + ")"

    def __init__(self, db: sqlite3.Connection, batch: int = BATCH):
        super().__init__()
        self.db = db
        self.batch = batch
        self.key_map: dict[str, str] = {}
        self.node_batch = []
        self.edge_batch = []
        self.nodes = 0
        self.edges = 0
        self.item_type = None
        self.item = None
        self.data_key = None
        self.data_buf = []
        self.graph_default = None

    def startElement(self, name, attrs):
        name = name.split(":")[-1]
        if name == "key":
            key_id = attrs.get("id")
            attr_name = attrs.get("attr.name", key_id)
            self.key_map[key_id] = attr_name
            self.db.execute(
                "INSERT INTO graphml_keys VALUES (?,?,?,?,?)",
                (key_id, attrs.get("for"), attr_name, attrs.get("attr.type"), None)
            )
        elif name == "graph":
            self.graph_default = attrs.get("edgedefault")
        elif name in ("node", "edge"):
            if self.item is not None:
                raise ValueError("GraphML节点或边出现异常嵌套")
            self.item_type = name
            self.item = {"id": attrs.get("id"), "data": {}}
            if name == "edge":
                self.item["source"] = attrs.get("source")
                self.item["target"] = attrs.get("target")
        elif name == "data" and self.item is not None:
            self.data_key = attrs.get("key")
            self.data_buf = []

    def characters(self, content):
        if self.data_key is not None:
            self.data_buf.append(content)

    def endElement(self, name):
        name = name.split(":")[-1]
        if name == "data" and self.data_key is not None:
            key = self.key_map.get(self.data_key, self.data_key)
            if key in self.item["data"]:
                raise ValueError(f"同一元素中出现重复属性 {key}")
            self.item["data"][key] = "".join(self.data_buf)
            self.data_key = None
            self.data_buf = []
        elif name == "node":
            a = self.item["data"]
            self.node_batch.append((
                str(self.item["id"]),
                num_float(a.get("x"), "node.x"),
                num_float(a.get("y"), "node.y"),
                json.dumps({k: v for k, v in a.items() if k not in {"x", "y"}},
                           ensure_ascii=False, separators=(",", ":"))
            ))
            self.nodes += 1
            if len(self.node_batch) >= self.batch:
                self.flush_nodes()
            self.item = None
            self.item_type = None
        elif name == "edge":
            a = self.item["data"]
            miss = [k for k in BASE_FIELDS + V3_FIELDS if k not in a]
            if miss:
                raise ValueError(f"GraphML第{self.edges}条边缺少字段：{miss}")
            eid = self.item["id"]
            source = self.item["source"]
            target = self.item["target"]
            if eid is None or source is None or target is None:
                raise ValueError(f"GraphML第{self.edges}条边缺少id/source/target")
            signal_ids = json.loads(a["v3_signal_ids_json"])
            scenic_ids = json.loads(a["v3_scenic_poi_ids_json"])
            charging_ids = json.loads(a["v3_car_charging_poi_ids_json"])
            for name_, ids in (("signal", signal_ids), ("scenic", scenic_ids), ("charging", charging_ids)):
                if not isinstance(ids, list):
                    raise ValueError(f"第{self.edges}条边 {name_} IDs不是JSON数组")
            sig_n = num_int(a["v3_signal_count_candidate"], "signal_count")
            if sig_n != len(signal_ids):
                raise ValueError(f"第{self.edges}条边红绿灯数量与ID数组不符")
            self.edge_batch.append((
                self.edges, str(eid), str(source), str(target),
                a["osmid"], a["highway"], a["name"],
                num_float(a["length"], "length"),
                num_float(a["speed_kph"], "speed_kph"),
                a["speed_source"], a["maxspeed_raw"], a["toll"], a["geometry"],
                num_float(a["v3_base_travel_time_s_est"], "base_travel_time"),
                sig_n,
                num_float(a["v3_signal_wait_s_candidate_est"], "signal_wait_s"),
                a["v3_signal_ids_json"], a["v3_signal_direction_status"],
                num_int(a["v3_scenic_unique_count_candidate"], "scenic_unique_count"),
                num_int(a["v3_scenic_core_count_candidate"], "scenic_core_count"),
                num_int(a["v3_scenic_extra_count_candidate"], "scenic_extra_count"),
                a["v3_scenic_poi_ids_json"],
                num_int(a["v3_car_charging_count_candidate"], "car_charging_count"),
                a["v3_car_charging_poi_ids_json"],
                json.dumps({k: v for k, v in a.items() if k not in BUILTIN_FIELDS},
                           ensure_ascii=False, separators=(",", ":"))
            ))
            self.edges += 1
            if len(self.edge_batch) >= self.batch:
                self.flush_edges()
                if self.edges % 200000 == 0:
                    print(f"    已转换有向边：{self.edges:,}", flush=True)
            self.item = None
            self.item_type = None

    def flush_nodes(self):
        if self.node_batch:
            self.db.executemany(self.NODE_INSERT, self.node_batch)
            self.node_batch.clear()
            self.db.commit()

    def flush_edges(self):
        if self.edge_batch:
            self.db.executemany(self.EDGE_INSERT, self.edge_batch)
            self.edge_batch.clear()
            self.db.commit()

    def endDocument(self):
        self.flush_nodes()
        self.flush_edges()
        if self.graph_default != "directed":
            raise ValueError("输入GraphML不是有向图")


# 输入清单：最终GraphML + 与之匹配的v3 CSV + 需要的POI主表与关联 + QA JSON。
# 选入的是最终交付数据，不包含原始PBF、早期GraphML、临时数据库和过程调试CSV。
def manifest(region: str):
    fix = Path("attributes") / f"{region}_v3" / "signal_direction_conflict_fix"
    qa = Path("attributes") / f"{region}_v3" / "signal_direction_conflict_fix_qa"
    attr = Path("attributes") / f"{region}_v3"
    graph = Path("processed") / f"{region}_driving_a1_fixed_v3_signal_direction_conflict_fallback.graphml"
    csvs = [
        ("edge_attributes", fix / "edge_v3_attributes_fixed.csv", True),
        ("signal_direction_links", fix / f"{region}_signal_direction_links_fixed.csv", True),
        ("signal_direction_pois", fix / f"{region}_signal_direction_poi_fixed.csv", True),
        ("direction_conflict_cases", fix / f"{region}_direction_conflict_cases.csv", False),
    ]
    jsons = [
        ("direction_final_validation", qa / f"{region}_direction_final_validation.json", True),
        ("direction_fix_summary", fix / f"{region}_signal_direction_conflict_fix_summary.json", False),
    ]
    if region == "nanshan":
        csvs += [
            ("traffic_signal_pois", attr / "traffic_signals_full" / "traffic_signals_full.csv", False),
            ("original_signal_links", attr / "traffic_signals_full" / "signal_edge_links.csv", False),
            ("scenic_pois", attr / "scenic_full" / "scenic_poi_full.csv", False),
            ("scenic_edge_links", attr / "scenic_full" / "scenic_edge_links_full.csv", False),
            ("charging_pois", attr / "charging_review" / "charging_poi_classified.csv", False),
            ("charging_edge_links", attr / "charging_route_check_full" / "charging_edges_full.csv", False),
            ("a3_performance", fix / "edge_attributes_a3_performance_signal_direction_fixed.csv", False),
        ]
    else:
        csvs += [
            ("poi_master", attr / "osm_poi_full.csv", True),
            ("poi_edge_links", attr / "poi_edge_links_full.csv", True),
            ("unresolved_osm_objects", attr / "unresolved_osm_objects.csv", False),
        ]
        jsons += [
            ("initial_v3_validation", attr / f"{region}_v3_validation.json", False),
        ]
    return graph, csvs, jsons


def import_csv(db: sqlite3.Connection, base: Path, tab: str, rel: Path,
               required: bool) -> int | None:
    path = base / rel
    if not path.is_file():
        if required:
            raise FileNotFoundError(f"必需CSV缺失：{path}")
        print(f"    可选文件缺失，跳过：{rel}", flush=True)
        return None
    # 避免OSM大型JSON/WKT字段触发csv默认128KiB长度限制。
    field_limit = sys.maxsize
    while True:
        try:
            csv.field_size_limit(field_limit)
            break
        except OverflowError:
            field_limit //= 10
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        headers = next(reader, None)
        if not headers:
            raise ValueError(f"CSV没有表头：{path}")
        if len(set(headers)) != len(headers) or any(not x for x in headers):
            raise ValueError(f"CSV表头重复或为空：{path}")
        # 使用TEXT保留OSM大整数ID及原CSV精确文本；edge_order转INTEGER便于高效JOIN。
        types = [
            "INTEGER" if x in ("graphml_edge_order", "a3_edge_id") else
            "REAL" if x in ("distance_m",) else "TEXT"
            for x in headers
        ]
        defs = ", ".join(qident(h) + " " + t for h, t in zip(headers, types))
        db.execute(f"CREATE TABLE {qident(tab)} ({defs})")
        placeholders = ",".join(["?"] * len(headers))
        sql = f"INSERT INTO {qident(tab)} VALUES ({placeholders})"
        edge_i = headers.index("graphml_edge_order") if "graphml_edge_order" in headers else -1
        count, batch = 0, []
        for values in reader:
            if not values:
                continue
            if len(values) != len(headers):
                raise ValueError(f"{path.name} CSV第{count + 2}行列数错误")
            if edge_i >= 0:
                if values[edge_i] == "":
                    raise ValueError(f"{path.name} CSV第{count+2}行缺少边序号")
                values[edge_i] = int(values[edge_i])
            batch.append(tuple(values))
            count += 1
            if len(batch) >= BATCH:
                db.executemany(sql, batch)
                batch.clear()
                db.commit()
        if batch:
            db.executemany(sql, batch)
            db.commit()

    db.execute("INSERT INTO source_files VALUES (?,?,?,?,?,?)", (
        tab, rel.as_posix(), path.stat().st_size, sha256_file(path),
        count, 1 if required else 0
    ))
    db.commit()
    print(f"    {tab}: {count:,}行", flush=True)
    return count


def import_json(db: sqlite3.Connection, base: Path, doc_name: str, rel: Path,
                required: bool):
    path = base / rel
    if not path.is_file():
        if required:
            raise FileNotFoundError(f"必需JSON缺失：{path}")
        return
    raw = path.read_text(encoding="utf-8-sig")
    json.loads(raw)
    db.execute("INSERT INTO json_documents VALUES (?,?,?)",
               (doc_name, rel.as_posix(), raw))
    db.commit()


def create_indexes_and_check(db: sqlite3.Connection, region: str):
    print("  [3/4] 建立节点/道路/POI索引并核对编号...", flush=True)
    db.execute("CREATE INDEX idx_edges_from ON edges(from_node)")
    db.execute("CREATE INDEX idx_edges_to ON edges(to_node)")
    db.execute("CREATE INDEX idx_edges_osmid ON edges(osmid)")
    db.execute("CREATE UNIQUE INDEX idx_edges_xml_id ON edges(edge_id)")
    for tab, field in [
        ("edge_attributes", "graphml_edge_order"),
        ("signal_direction_links", "graphml_edge_order"),
        ("signal_direction_links", "signal_id"),
        ("signal_direction_pois", "signal_id"),
        ("poi_edge_links", "graphml_edge_order"),
        ("poi_edge_links", "poi_id"),
        ("poi_master", "poi_id"),
        ("traffic_signal_pois", "signal_id"),
        ("scenic_pois", "poi_id"),
        ("charging_pois", "site_id"),
        ("scenic_edge_links", "graphml_edge_order"),
        ("charging_edge_links", "graphml_edge_order"),
    ]:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tab,)).fetchone()
        if exists:
            cols = {r[1] for r in db.execute(f"PRAGMA table_info({qident(tab)})")}
            if field in cols:
                unique = "UNIQUE " if tab == "edge_attributes" and field == "graphml_edge_order" else ""
                db.execute(f"CREATE {unique}INDEX {qident('idx_' + tab + '_' + field)} ON {qident(tab)} ({qident(field)})")
    db.commit()

    expected = EXPECTED[region]
    nodes = db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    edges = db.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    attrs = db.execute("SELECT COUNT(*) FROM edge_attributes").fetchone()[0]
    if (nodes, edges, attrs) != (expected["nodes"], expected["edges"], expected["edges"]):
        raise ValueError(f"{region}入库数量不符：nodes={nodes}, edges={edges}, edge_attributes={attrs}")
    csv_errors = db.execute("""
       SELECT COUNT(*) FROM edge_attributes a LEFT JOIN edges e
       ON e.edge_order = a.graphml_edge_order
       WHERE e.edge_order IS NULL
          OR e.edge_id <> a.graphml_xml_edge_id
          OR e.from_node <> a.from_node
          OR e.to_node <> a.to_node
    """).fetchone()[0]
    if csv_errors:
        raise ValueError(f"{region}边属性CSV与GraphML编号/方向不一致：{csv_errors}行")
    endpoint_errors = db.execute("""
       SELECT COUNT(*) FROM edges e
       LEFT JOIN nodes u ON u.node_id=e.from_node
       LEFT JOIN nodes v ON v.node_id=e.to_node
       WHERE u.node_id IS NULL OR v.node_id IS NULL
    """).fetchone()[0]
    if endpoint_errors:
        raise ValueError(f"{region}存在端点未入库的边：{endpoint_errors}条")
    # 信号灯的候选关联不应有无法对应路网的edge_order。
    orphan_links = db.execute("""
       SELECT COUNT(*) FROM signal_direction_links l
       LEFT JOIN edges e ON e.edge_order=l.graphml_edge_order
       WHERE e.edge_order IS NULL
    """).fetchone()[0]
    if orphan_links:
        raise ValueError(f"{region}信号灯关联引用不存在的边：{orphan_links}条")
    db.execute("INSERT INTO meta VALUES (?,?)", ("converted_nodes", str(nodes)))
    db.execute("INSERT INTO meta VALUES (?,?)", ("converted_edges", str(edges)))
    db.execute("INSERT INTO meta VALUES (?,?)", ("converted_edge_attributes_rows", str(attrs)))
    db.execute("INSERT INTO meta VALUES (?,?)", ("edge_id_definition", "graphml_edge_order = XML edge order, zero-based"))
    db.execute("INSERT INTO meta VALUES (?,?)", ("coordinate_system", "WGS84 longitude/latitude (x,y)"))
    db.commit()
    print(f"    校验通过：{nodes:,}节点、{edges:,}有向边，原边ID/方向一致。", flush=True)


def convert_region(base: Path, region: str, output_dir: Path):
    graph_rel, csv_manifest, json_manifest = manifest(region)
    graph = base / graph_rel
    if not graph.is_file():
        raise FileNotFoundError(f"{region}最终GraphML缺失：{graph}")
    for tab, rel, required in csv_manifest:
        if required and not (base / rel).is_file():
            raise FileNotFoundError(f"{region}必需CSV缺失：{base / rel}")
    for name, rel, required in json_manifest:
        if required and not (base / rel).is_file():
            raise FileNotFoundError(f"{region}必需JSON缺失：{base / rel}")

    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"{region}.sqlite"
    building = output_dir / f".{region}.sqlite.building"
    if target.exists() or building.exists():
        raise FileExistsError(f"{region} SQLite已存在或存在未清理临时文件：\n{target}\n{building}\n"
                              "不会覆盖，请先检查旧文件并自行归档。")
    # 这是预估提醒，实际DB大小受索引和WKT几何长度影响。
    estimated = graph.stat().st_size + sum(
        (base / rel).stat().st_size for _, rel, _ in csv_manifest if (base / rel).is_file()
    )
    free = shutil.disk_usage(output_dir).free
    if free < estimated * 2.0:
        raise OSError(
            f"{region}可用磁盘空间偏少：剩余{free/2**30:.2f}GiB，"
            f"GraphML+CSV输入约{estimated/2**30:.2f}GiB；"
            "请释放空间或使用 --output 指向其他磁盘。"
        )
    print(f"\n[{region}] [1/4] 核对最终GraphML版本及输入文件...", flush=True)
    graph_sha = sha256_file(graph)
    if graph_sha != EXPECTED[region]["sha256"]:
        raise ValueError(
            f"{region}不是冻结的最终GraphML版本！\n实际SHA256={graph_sha}\n"
            f"应为SHA256={EXPECTED[region]['sha256']}\n不会导入旧版或未知版本。"
        )
    print(f"  GraphML SHA-256匹配，文件大小 {graph.stat().st_size/2**20:.1f}MiB", flush=True)
    db = None
    try:
        db = sqlite3.connect(str(building))
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA cache_size=-65536")
        db.execute("PRAGMA foreign_keys=OFF")
        create_schema(db)
        for k, value in [
            ("region", region),
            ("final_graphml_relative_path", graph_rel.as_posix()),
            ("final_graphml_sha256", graph_sha),
            ("final_graphml_bytes", str(graph.stat().st_size)),
            ("schema_version", "A1_v3_sqlite_1"),
        ]:
            db.execute("INSERT INTO meta VALUES (?,?)", (k, value))
        db.commit()

        print("  [2/4] 流式解析GraphML并导入路网...", flush=True)
        handler = SAXGraphImporter(db)
        parser = xml.sax.make_parser()
        parser.setFeature(xml.sax.handler.feature_namespaces, False)
        parser.setContentHandler(handler)
        parser.parse(str(graph))
        print(f"    GraphML：{handler.nodes:,}节点，{handler.edges:,}有向边", flush=True)
        if (handler.nodes, handler.edges) != (
            EXPECTED[region]["nodes"], EXPECTED[region]["edges"]
        ):
            raise ValueError(f"{region}GraphML节点/有向边数量不符")

        for tab, rel, required in csv_manifest:
            import_csv(db, base, tab, rel, required)
        for name, rel, required in json_manifest:
            import_json(db, base, name, rel, required)

        create_indexes_and_check(db, region)
        print("  [4/4] SQLite完整性检查与发布...", flush=True)
        result = db.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise ValueError(f"SQLite integrity_check失败：{result}")
        db.execute("PRAGMA optimize")
        db.commit()
        db.close()
        db = None
        os.replace(building, target)
        print(f"  完成：{target} ({target.stat().st_size / 2**20:.1f}MiB)", flush=True)
    except Exception:
        if db is not None:
            db.close()
        if building.exists():
            building.unlink()
        raise


def main():
    ap = argparse.ArgumentParser(description="将A1南山/深圳/广东最终GraphML与配套CSV导入SQLite")
    ap.add_argument("--region", choices=("all", "nanshan", "shenzhen", "guangdong"),
                    default="all", help="默认转换全部三份，或选择单个区域")
    ap.add_argument("--project", default=None, help="route-plan-main项目根目录（可省略）")
    ap.add_argument("--output", default=None, help="输出文件夹，默认数据目录下sqlite_final_v3")
    args = ap.parse_args()
    base = find_base(args.project)
    output_dir = Path(args.output).expanduser().resolve() if args.output else base / "sqlite_final_v3"
    regions = ["nanshan", "shenzhen", "guangdong"] if args.region == "all" else [args.region]
    print("A1最终路网与POI转SQLite")
    print("输入目录：", base)
    print("输出目录：", output_dir)
    print("区域：", ", ".join(regions))
    print("原始GraphML和CSV只读；不覆盖既有SQLite。", flush=True)
    for region in regions:
        convert_region(base, region, output_dir)
    print("\n全部区域转换成功。", flush=True)


if __name__ == "__main__":
    main()