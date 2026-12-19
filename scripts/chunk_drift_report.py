# -*- coding: utf-8 -*-
"""存量库 ↔ 当前切题器漂移报告（只读）。

回答三个问题：
  1. 库里每篇文档的题行，和"用当前 chunker 重新切一遍"的结果差多少？（STALE_FEWER / STALE_MORE）
     —— 库内没有 chunker 版本戳，G1–G10 都看不出"存量是旧切题器切的"；这里用重切一遍直接量。
  2. 哪些文档库内和重切都是 0 题、但结构上明显有题？（ZERO_BOTH_STRUCTURED）
     —— 这类是切题器真漏（如 '- ' 列表题、'1：' 编号），重抽也救不回来，要改规则。
  3. 重切后仍可疑的文档：GIANT_ANSWER（单题答案 >3000 字，多半吞了后面的题）、
     UNREC_NUMBERED（见到却没成题的编号行 ≥10 且 ≥ 题数，编号体系没认全）。
     —— 重抽也救不回，同样要改规则。

只读：kb.sqlite 用 mode=ro 打开，不写库、不写语料；只写 --out 指定的 CSV 与 stdout 摘要 JSON。

用法：
  python scripts/chunk_drift_report.py --db <kb.sqlite> --md-root <语料根>/20-题库MD --out drift.csv
      [--min-delta 3] [--min-ratio 0.2] [--limit 0] [--shape 面经清单]

口径：fresh 直接走生产 `extract.text_of`（NFKC + 最短长度阈值 + 非题目型标题去 `#`；传 md-root
做句柄级校验）再按落库口径 `extract._rows_from_text`（含 q_key 去重、过短题干丢弃）计数，
与 `extract` 写库路径一致。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mianjing_kb.chunker import chunk_v2  # noqa: E402
from mianjing_kb.extract import _rows_from_text, text_of  # noqa: E402

RE_BULLET = re.compile(r"^\s*[-+•*]\s+\S")
RE_NUM = re.compile(r"^\s*(?:#{1,6}\s+)?(?:\d{1,3}\s*[.、．)）:：]|[（(]\d{1,3}[)）]|[一二三四五六七八九十]+、)\s*\S")
RE_QMARK = re.compile(r"[?？]")

GIANT_ANSWER_CHARS = 3000     # 单题答案超过此长度：多半吞了后面的题
UNREC_MIN_LINES = 10          # 见到却没成题的编号行 ≥ 此值且 ≥ 现切题数：编号体系没认全


def structure_features(text: str) -> dict:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return {
        "nonempty": len(lines),
        "bullets": sum(1 for ln in lines if RE_BULLET.match(ln)),
        "numbered": sum(1 for ln in lines if RE_NUM.match(ln)),
        "qmarks": sum(len(RE_QMARK.findall(ln)) for ln in lines),
    }


def structured(f: dict) -> bool:
    """结构上"像有题"的粗判：足够多的列表/编号行，或多个问号。只用于给零题文档排队，不做判定。"""
    return f["bullets"] >= 8 or f["numbered"] >= 3 or f["qmarks"] >= 3


def _diag(text: str) -> dict:
    """诊断来自 chunk_v2 自带信号：`coverage` 是字符覆盖率，答案吞题时仍≈1.0，不能当召回用；
    真正有用的是 `unrecognized_numbered`（见到却没成题的编号行）和答案长度分布（超长答案≈吞了后面的题）。"""
    v2 = chunk_v2(text)
    lens = [len(it.get("a") or "") for it in v2["items"]]
    return {"unrec": (v2.get("unrecognized_numbered") or {}).get("lines", 0),
            "max_a": max(lens) if lens else 0,
            "mean_a": int(sum(lens) / len(lens)) if lens else 0,
            "n_items": len(v2["items"])}


def fresh_count(doc_hash: str, text: str) -> tuple[int, str, dict]:
    """返回 (现切题数, 口径, 诊断)。text 是 `extract.text_of` 的输出（"" 表示不足最短长度）。"""
    if not text:
        return 0, "short", {"unrec": 0, "max_a": 0, "mean_a": 0}
    diag = _diag(text)
    return len(_rows_from_text(doc_hash, text)), "exact", diag


def classify(fresh: int, db_total: int, db_active: int, feat: dict,
             min_delta: int, min_ratio: float, diag: dict | None = None) -> list[str]:
    flags: list[str] = []
    diag = diag or {}
    if diag.get("max_a", 0) > GIANT_ANSWER_CHARS:
        flags.append("GIANT_ANSWER")
    if diag.get("unrec", 0) >= UNREC_MIN_LINES and diag.get("unrec", 0) >= fresh:
        flags.append("UNREC_NUMBERED")
    base = max(db_total, 1)
    if fresh - db_total >= min_delta and (fresh - db_total) / base >= min_ratio:
        flags.append("STALE_FEWER")      # 库内比现切少：存量落后于切题器，可先定向重抽
    if db_total - fresh >= min_delta and (db_total - fresh) / max(fresh, 1) >= min_ratio:
        flags.append("STALE_MORE")       # 库内比现切多：库里有现切题器已不会产出的题（常是碎片/假题）
    if fresh == 0 and db_total == 0 and structured(feat):
        flags.append("ZERO_BOTH_STRUCTURED")   # 切题器真漏：重抽也救不回
    if db_total and db_active == 0:
        flags.append("ALL_INACTIVE")
    return flags


def run(db: Path, md_root: Path, out: Path, *, min_delta: int, min_ratio: float,
        limit: int, shape: str | None) -> dict:
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        sql = """
        SELECT s.doc_hash, s.file_name, COALESCE(s.doc_shape_guess,'') AS shape, p.md_rel,
               (SELECT COUNT(*) FROM questions q WHERE q.doc_hash=s.doc_hash) AS db_total,
               (SELECT COUNT(*) FROM questions q WHERE q.doc_hash=s.doc_hash
                  AND COALESCE(q.record_status,'active')='active') AS db_active
        FROM source_documents s JOIN document_products p ON p.doc_hash=s.doc_hash
        WHERE s.status='processed' AND p.md_rel IS NOT NULL AND p.md_rel<>''
        """
        params: list = []
        if shape:
            sql += " AND s.doc_shape_guess=?"
            params.append(shape)
        sql += " ORDER BY s.doc_hash"
        if limit:
            sql += f" LIMIT {int(limit)}"
        docs = con.execute(sql, params).fetchall()
    finally:
        con.close()

    rows, unreadable = [], 0
    for d in docs:
        p = md_root / d["md_rel"]
        text = text_of(p, root=md_root)          # None=读失败/被拒；""=不足最短长度
        if text is None:
            unreadable += 1
            rows.append({**dict(d), "fresh": "", "mode": "unreadable", "delta": "", "flags": "MD_UNREADABLE",
                         "nonempty": "", "bullets": "", "numbered": "", "qmarks": "",
                         "unrec": "", "max_a": "", "mean_a": ""})
            continue
        feat = structure_features(text)
        fresh, mode, diag = fresh_count(d["doc_hash"], text)
        flags = classify(fresh, d["db_total"], d["db_active"], feat, min_delta, min_ratio, diag)
        rows.append({**dict(d), "fresh": fresh, "mode": mode, "delta": fresh - d["db_total"],
                     "flags": "|".join(flags), **feat, "unrec": diag["unrec"],
                     "max_a": diag["max_a"], "mean_a": diag["mean_a"]})

    def sort_key(r):
        return (-(r["delta"] if isinstance(r["delta"], int) else 0), r["doc_hash"])
    rows.sort(key=sort_key)
    cols = ["doc_hash", "file_name", "shape", "md_rel", "db_total", "db_active", "fresh", "mode", "delta",
            "flags", "unrec", "max_a", "mean_a", "nonempty", "bullets", "numbered", "qmarks"]
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    flag_count = Counter(fl for r in rows for fl in (r["flags"].split("|") if r["flags"] else []))
    by_shape: dict[str, Counter] = {}
    for r in rows:
        for fl in (r["flags"].split("|") if r["flags"] else []):
            by_shape.setdefault(r["shape"] or "(空)", Counter())[fl] += 1
    ints = [r for r in rows if isinstance(r["delta"], int)]
    return {
        "docs": len(rows), "unreadable": unreadable,
        "flags": dict(flag_count),
        "by_shape": {k: dict(v) for k, v in sorted(by_shape.items())},
        "missing_questions_if_reextracted": sum(r["delta"] for r in ints if r["delta"] > 0),
        "extra_questions_not_reproducible": -sum(r["delta"] for r in ints if r["delta"] < 0),
        "out": str(out),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="存量库 ↔ 当前切题器漂移报告（只读）")
    ap.add_argument("--db", required=True, help="kb.sqlite")
    ap.add_argument("--md-root", required=True, help="20-题库MD 目录（md_rel 的根）")
    ap.add_argument("--out", default="chunk_drift.csv")
    ap.add_argument("--min-delta", type=int, default=3)
    ap.add_argument("--min-ratio", type=float, default=0.2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--shape", default=None, help="只看某个 doc_shape_guess")
    a = ap.parse_args(argv)
    if not Path(a.db).exists():
        print(json.dumps({"error": f"库不存在：{a.db}"}, ensure_ascii=False)); return 2
    if not Path(a.md_root).is_dir():
        print(json.dumps({"error": f"md-root 不是目录：{a.md_root}"}, ensure_ascii=False)); return 2
    res = run(Path(a.db), Path(a.md_root), Path(a.out), min_delta=a.min_delta, min_ratio=a.min_ratio,
              limit=a.limit, shape=a.shape)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
