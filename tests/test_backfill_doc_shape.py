# -*- coding: utf-8 -*-
"""backfill_doc_shape：从 md 计算并回填 source_documents 形态启发式列。"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mianjing_kb.kb import db as kbdb  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location(
        "backfill_doc_shape", ROOT / "scripts" / "backfill_doc_shape.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_backfill_doc_shape_apply(tmp_path):
    mod = _load()
    corpus = tmp_path / "corpus"
    md_dir = corpus / "20-题库MD"
    md_dir.mkdir(parents=True)
    body = "\n\n".join(
        f"## {i}. 第{i}题：请说明 JVM 运行时数据区与垃圾回收机制？\n\n"
        f"参考答案{i}：堆、栈、方法区与程序计数器，常见收集器包括 G1、ZGC 与 CMS。"
        for i in range(1, 6)
    ) + "\n"
    (md_dir / "a.md").write_text(body, encoding="utf-8")
    dbp = tmp_path / "kb.sqlite"
    con = kbdb.connect(dbp)
    con.execute(
        "INSERT INTO source_documents(doc_hash, sha256, file_name, src_path, batch_id,"
        " first_seen_at, last_seen_at, category) VALUES ('d1','s','a.md','x','b','t','t','题库')")
    con.execute(
        "INSERT INTO document_products(doc_hash, md_rel, text_source, updated_at) "
        "VALUES ('d1','a.md','md','t')")
    con.commit()
    con.close()

    items = mod.compute_shapes(dbp, corpus)
    assert len(items) == 1 and items[0]["doc_shape_guess"] == "编号题库"
    assert mod.main(["--db", str(dbp), "--corpus-root", str(corpus), "--apply"]) == 0
    con = sqlite3.connect(dbp)
    shape, conf = con.execute(
        "SELECT doc_shape_guess, doc_shape_confidence FROM source_documents WHERE doc_hash='d1'"
    ).fetchone()
    con.close()
    assert shape == "编号题库" and conf in ("high", "medium", "low")
    assert list((tmp_path / "backups").glob("kb-*.db"))
