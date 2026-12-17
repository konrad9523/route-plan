#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A1 只读本地 SQLite 结构与覆盖检查。不写数据库、不访问网络。

使用：
  python scripts/check_local_sqlite.py "D:/.../shenzhen_merged.sqlite"
  python scripts/check_local_sqlite.py "D:/.../shenzhen_merged.sqlite" --expected-edges 176971

注意：输出是结构/速度数据检查，不代表算法已使用该数据库。
"""
import argparse
import hashlib
import json
import sqlite3
from pathlib import Path


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def safe_identifier(value):
    # 表名仅从 sqlite_master 读取，但仍对引号做转义
    return '"' + value.replace('"', '""') + '"'


def count(c, table):
    return c.execute("SELECT COUNT(*) FROM " + safe_identifier(table)).fetchone()[0]


def main():
    parser = argparse.ArgumentParser(description="A1 本地 SQLite 只读验收")
    parser.add_argument("db", type=Path)
    parser.add_argument("--expected-edges", type=int)
    parser.add_argument("--expected-nodes", type=int)
    parser.add_argument("--expected-sha256")
    args = parser.parse_args()

    if not args.db.is_file():
        parser.error("数据库不存在: " + str(args.db))
    actual_sha = sha256(args.db)
    c = sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        c.execute("PRAGMA query_only = ON")
        checks = [r[0] for r in c.execute("PRAGMA integrity_check").fetchall()]
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        out = {
            "db_name": args.db.name,
            "sha256": actual_sha,
            "sqlite_integrity": checks,
            "tables": sorted(tables),
        }

        for table in ("nodes", "edges", "a1_speed_observations", "a1_speed_snapshots",
                      "a1_speed_edge_slot_selected"):
            if table in tables:
                out[table + "_rows"] = count(c, table)

        if "edges" in tables:
            cols = {r[1] for r in c.execute("PRAGMA table_info(edges)")}
            if "edge_order" in cols:
                distinct, nulls = c.execute(
                    "SELECT COUNT(DISTINCT edge_order), SUM(edge_order IS NULL) FROM edges"
                ).fetchone()
                out["edge_order_distinct"] = distinct
                out["edge_order_nulls"] = nulls

        if "a1_speed_edge_slot_selected" in tables:
            cols = {r[1] for r in c.execute(
                "PRAGMA table_info(a1_speed_edge_slot_selected)"
            )}
            if "edge_order" in cols:
                out["selected_speed_unique_edges"] = c.execute(
                    "SELECT COUNT(DISTINCT edge_order) FROM a1_speed_edge_slot_selected"
                ).fetchone()[0]
                if "slot_label" in cols:
                    out["selected_speed_by_slot"] = {
                        str(slot): n for slot, n in c.execute(
                            "SELECT slot_label, COUNT(DISTINCT edge_order) "
                            "FROM a1_speed_edge_slot_selected GROUP BY slot_label"
                        )
                    }
                if out.get("edges_rows"):
                    out["selected_speed_edge_pct"] = round(
                        out["selected_speed_unique_edges"] / out["edges_rows"] * 100, 5
                    )

        issues = []
        if checks != ["ok"]:
            issues.append("SQLite integrity_check 未通过")
        if args.expected_edges is not None and out.get("edges_rows") != args.expected_edges:
            issues.append("有向边数量与期望不一致")
        if args.expected_nodes is not None and out.get("nodes_rows") != args.expected_nodes:
            issues.append("节点数量与期望不一致")
        if args.expected_sha256 is not None and actual_sha.lower() != args.expected_sha256.lower():
            issues.append("文件SHA256与期望不一致")
        if "edge_order_distinct" in out and (
            out["edge_order_distinct"] != out["edges_rows"] or out["edge_order_nulls"] != 0
        ):
            issues.append("edge_order存在空值或重复")
        out["status"] = "PASS" if not issues else "FAIL"
        out["issues"] = issues
        print(json.dumps(out, ensure_ascii=False, indent=2))
        raise SystemExit(0 if not issues else 2)
    finally:
        c.close()


if __name__ == "__main__":
    main()
