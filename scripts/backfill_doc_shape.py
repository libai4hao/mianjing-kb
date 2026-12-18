# -*- coding: utf-8 -*-
"""回填 `source_documents.doc_shape_guess/doc_shape_confidence`（启发式候选，非人工 gold 标签）。

逐篇读取 `document_products.md_rel` 对应的 md 文本，调用 `chunk_seed.text_features` +
`chunk_seed.guess_doc_shape(feat, "", category)`，把结果写入 source_documents。
默认 dry-run（只读统计，不写库）；`--apply` 前先热备份，单事务更新。

用法：
  python scripts/backfill_doc_shape.py [--db <kb.sqlite>] [--corpus-root <语料根>]
      [--apply] [--limit N]
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mianjing_kb import chunk_seed, extract  # noqa: E402
from mianjing_kb.kb import config, db as kbdb, paths  # noqa: E402


def _md_text(path: Path, root: Path | None = None) -> str | None:
    """读 md 文本（调用方已做 containment/no-follow 校验；root 传给 extract 做句柄级校验）。"""
    try:
        return extract.text_of(path, root=root)
    except Exception:  # noqa: BLE001
        return None


def compute_shapes(db_path: Path, corpus_root: Path, *, limit: int = 0) -> list[dict]:
    """只读计算每篇有 md_rel 的文档形态候选。"""
    con = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT s.doc_hash, COALESCE(s.category, '') AS category, p.md_rel
            FROM source_documents s
            JOIN document_products p ON p.doc_hash = s.doc_hash
            WHERE p.md_rel IS NOT NULL AND TRIM(p.md_rel) <> ''
            ORDER BY s.doc_hash
            """
        ).fetchall()
        if limit > 0:
            rows = rows[:limit]
        base_roots = (corpus_root / "20-题库MD", corpus_root)
        out: list[dict] = []
        for r in rows:
            rel = str(r["md_rel"])
            p = None
            found_base = None
            for base in base_roots:
                try:
                    cand = paths.safe_join(base, rel, must_exist=True)
                    paths.ensure_no_link(cand, root=base)
                except Exception:  # noqa: BLE001
                    continue
                if cand.is_file():
                    p, found_base = cand, base
                    break
            if p is None:
                out.append({"doc_hash": r["doc_hash"], "doc_shape_guess": "未知",
                            "doc_shape_confidence": "low"})
                continue
            text = _md_text(p, root=found_base)
            if not text:
                shape, conf = "未知", "low"
            else:
                feat = chunk_seed.text_features(text, 0)
                shape, conf = chunk_seed.guess_doc_shape(feat, "", r["category"] or "")
            out.append({"doc_hash": r["doc_hash"], "doc_shape_guess": shape,
                        "doc_shape_confidence": conf})
        return out
    finally:
        con.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回填 source_documents 文档形态启发式列")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--apply", action="store_true", help="写入 kb.sqlite（默认 dry-run）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 篇（调试用）")
    args = ap.parse_args(argv)

    db_path = Path(args.db)
    corpus_root = Path(args.corpus_root)
    if not db_path.exists():
        print(json.dumps({"error": f"库不存在：{db_path}"}, ensure_ascii=False))
        return 2
    if not corpus_root.exists():
        print(json.dumps({"error": f"语料根不存在：{corpus_root}"}, ensure_ascii=False))
        return 2

    items = compute_shapes(db_path, corpus_root, limit=max(0, args.limit))
    by_shape = collections.Counter(x["doc_shape_guess"] for x in items)
    by_conf = collections.Counter(x["doc_shape_confidence"] for x in items)
    summary = {
        "db": str(db_path), "docs": len(items),
        "by_shape": dict(by_shape), "by_confidence": dict(by_conf),
        "applied": bool(args.apply),
    }
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        return 0

    backup = kbdb.backup_db(db_path, label="pre-doc-shape-backfill")
    summary["backup"] = str(backup)
    conn = kbdb.connect(db_path)   # 应用 035 迁移
    try:
        conn.executemany(
            "UPDATE source_documents SET doc_shape_guess=?, doc_shape_confidence=? "
            "WHERE doc_hash=?",
            [(x["doc_shape_guess"], x["doc_shape_confidence"], x["doc_hash"]) for x in items],
        )
        conn.commit()
        top = conn.execute("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
                           ).fetchone()[0]
        summary["schema_version"] = top
    finally:
        conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
