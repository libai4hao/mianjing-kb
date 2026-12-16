# -*- coding: utf-8 -*-
"""切题错误抽样 100 例与归类（kb chunk-errors，只读）。

抽样框：dev_seed.json 的 55 篇（实际可解析 54 篇；1 篇 unresolved）经 `chunk_v2`
输出、并被诊断判为疑似错误的问题（不含 `a_empty` / 短问句这种常为正常的形态）。
按固定优先级归为 8 个互斥主类，固定随机种子抽 100 例：
  answer_bleed / label_as_question / narrative_as_question / ghost_answer /
  answer_marker_in_question / multi_question_merged / question_tail_text /
  weak_or_fragment_question
输出：
  --out（仓库可跟踪）：只含 doc_hash/line_start/类别/flags，不含题干/答案文本；
  --detail（本机 build/）：含 q/a 截断片段，供人工复核，gitignored。
本模块不写库、不改切题器。
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import random
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import chunk_diag as D, chunk_gold, chunk_regress, chunker as C, extract  # noqa: E402
from mianjing_kb.kb import config, db as kbdb  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DEV_SEED = REPO_ROOT / "eval" / "chunk_gold" / "dev_seed.json"
OUT_FILE = REPO_ROOT / "eval" / "chunk_gold" / "error_sample_100.json"
DETAIL_FILE = REPO_ROOT / "build" / "chunk_errors_100.json"
DEFAULT_SAMPLE = 100
DEFAULT_SEED = 20261217
CATEGORIES = (
    "answer_bleed",
    "label_as_question",
    "narrative_as_question",
    "ghost_answer",
    "answer_marker_in_question",
    "multi_question_merged",
    "question_tail_text",
    "weak_or_fragment_question",
)


def classify_item(it: dict) -> str | None:
    """按固定优先级给单个题项归类；不属于 8 类疑似错误返回 None。"""
    q = it.get("q") or ""
    a = it.get("a") or ""
    if D.bleed_lines(a):
        return "answer_bleed"
    if D.RE_LABEL.match(C.strip_bold(q.strip())):
        return "label_as_question"
    if D.RE_NARR.search(q):
        return "narrative_as_question"
    if a.strip() and C._toc_ghost_answer(a):
        return "ghost_answer"
    qs = [m.start() for m in re.finditer(r"[?？]", q)]
    tail = bool(qs) and len(q) - qs[0] - 1 >= 10
    if tail and D.RE_TAIL_MARK.search(q[qs[0] + 1:]):
        return "answer_marker_in_question"
    if len(qs) >= 2:
        return "multi_question_merged"
    if tail:
        return "question_tail_text"
    if not C._heading_questionish(q):
        return "weak_or_fragment_question"
    return None


def _qhash(q: str) -> str:
    return hashlib.sha256((q or "").strip().encode("utf-8")).hexdigest()[:16]


def item_flags(q: str, a: str, category: str) -> dict:
    """把归类结果回填为可核对的原始标志（必须从 q/a/category 计算，不能读 raw item）。"""
    qmarks = len(re.findall(r"[?？]", q or ""))
    first_q = re.search(r"[?？]", q or "")
    return {
        "weak": category == "weak_or_fragment_question",
        "q_multi": qmarks >= 2,
        "q_tail_label": category == "answer_marker_in_question",
        "q_tail": bool(first_q and len((q or "")[first_q.end():]) >= 10),
        "q_label": category == "label_as_question",
        "q_narr": category == "narrative_as_question",
        "a_bleed": category == "answer_bleed",
        "a_ghost": category == "ghost_answer",
    }


def collect_candidates(conn, corpus_root: Path, manifest: dict) -> tuple[list[dict], int]:
    """遍历 dev_seed 文档，返回 (候选记录, 解析成功篇数)。"""
    docs_meta = manifest.get("docs") or {}
    out: list[dict] = []
    resolved_docs = 0
    for dh in sorted(docs_meta):
        meta = docs_meta[dh] or {}
        if meta.get("status") not in (None, "ok"):
            continue
        resolved = chunk_regress.resolve_text(conn, corpus_root, dh)
        if resolved is None:
            continue
        try:
            prod_text = extract.text_of(resolved[2])
        except Exception:
            continue
        if prod_text is None:
            continue
        resolved_docs += 1
        lines = prod_text.splitlines()
        v2 = C.chunk_v2(prod_text)
        for idx, it in enumerate(v2.get("items") or []):
            cat = classify_item(it)
            if not cat:
                continue
            q = it.get("q") or ""
            a = it.get("a") or ""
            start, _end = chunk_gold.item_bounds(prod_text, lines, it.get("span") or (0, 0))
            out.append({
                "doc_hash": dh,
                "doc_shape_guess": meta.get("doc_shape_guess") or "",
                "item_index": idx,
                "line_start": start,
                "q_sha256": _qhash(q),
                "q_len": len(q),
                "a_len": len(a),
                "category": cat,
                "flags": item_flags(q, a, cat),
                "q": q[:300],
                "a": a[:300],
            })
    return out, resolved_docs


def sample_and_summarize(candidates: list[dict], sample_size: int = DEFAULT_SAMPLE,
                         seed: int = DEFAULT_SEED) -> tuple[list[dict], dict]:
    ordered = sorted(candidates, key=lambda r: (
        r["doc_hash"], r["line_start"], r["item_index"], r["q_sha256"]))
    rng = random.Random(seed)
    n = min(sample_size, len(ordered))
    picked = rng.sample(ordered, n)
    picked.sort(key=lambda r: (r["doc_hash"], r["line_start"], r["item_index"]))
    for i, r in enumerate(picked, 1):
        r["sample_no"] = i
    counts = collections.Counter(r["category"] for r in picked)
    pool_counts = collections.Counter(r["category"] for r in ordered)
    by_doc = collections.Counter(r["doc_hash"] for r in picked)
    by_doc_shape = collections.Counter(r["doc_shape_guess"] for r in picked)
    summary = {
        "sample_size": n,
        "pool_total": len(ordered),
        "pool_by_category": {k: pool_counts.get(k, 0) for k in CATEGORIES if pool_counts.get(k)},
        "sample_by_category": {k: counts.get(k, 0) for k in CATEGORIES if counts.get(k)},
        "top_category": counts.most_common(1)[0][0] if counts else None,
        "top_count": counts.most_common(1)[0][1] if counts else 0,
        "sample_by_doc_count": len(by_doc),
        "sample_by_doc_shape": dict(sorted(by_doc_shape.items())),
        "note": "诊断标志抽样的候选错误（启发式归类），非人工 gold；q_text/a_text 只在 build/ 明细",
    }
    return picked, summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="切题错误抽样 100 例与归类（只读）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--manifest", default=str(DEV_SEED))
    ap.add_argument("--out", default=str(OUT_FILE))
    ap.add_argument("--detail", default=str(DETAIL_FILE))
    ap.add_argument("--sample-size", type=int, default=DEFAULT_SAMPLE)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    conn = sqlite3.connect(kbdb.ro_uri(Path(args.db)), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cands, resolved_docs = collect_candidates(conn, Path(args.corpus_root), manifest)
    finally:
        conn.close()
    picked, summary = sample_and_summarize(cands, args.sample_size, args.seed)
    safe = {
        "schema": 1, "kind": "chunk_error_sample", "created_at": date.today().isoformat(),
        "method": "diagnostic_flag_priority_deterministic_sample",
        "seed": args.seed,
        "manifest_docs": len(manifest.get("docs") or {}),
        "resolved_docs": resolved_docs,
        "summary": summary,
        "items": [{k: v for k, v in r.items() if k not in ("q", "a")} for r in picked],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(safe, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    detail = Path(args.detail)
    detail.parent.mkdir(parents=True, exist_ok=True)
    detail.write_text(json.dumps({"schema": 1, "created_at": date.today().isoformat(),
                                  "summary": summary, "items": picked},
                                 ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    else:
        print(f"[ok] error sample {summary['sample_size']}/{summary['pool_total']} "
              f"(docs={resolved_docs}) → {out}")
        print(f"     categories: {summary['sample_by_category']}")
        print(f"     top: {summary['top_category']} ({summary['top_count']})")
        print(f"     detail (含题干/答案片段，勿提交): {detail}")
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
