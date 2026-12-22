# -*- coding: utf-8 -*-
"""切题错误抽样 100 例与归类（kb chunk-errors，只读）。

抽样框：dev_seed.json 的 55 篇（实际可解析 54 篇；1 篇 unresolved）经 `chunk_v2`
输出、并被诊断判为疑似错误的问题（不含 `a_empty` / 短问句这种常为正常的形态）。
抽样前逐篇校验 dev_seed 冻结的 `text_sha256`：缺失记 unfrozen、不符记 stale，
默认都不进入抽样池；`--allow-current-text` 才显式按当前语料重采样并标记。
按固定优先级归为 8 个互斥主类，固定随机种子抽 100 例：
  answer_bleed / label_as_question / narrative_as_question / ghost_answer /
  answer_marker_in_question / multi_question_merged / question_tail_text /
  weak_or_fragment_question
每例附 `flags`（独立诊断标志，同一题可多个为 true，不是 one-hot 主类）：
  weak / q_multi / q_tail / q_tail_label / q_label / q_narr / a_bleed / a_ghost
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


def diagnostic_flags(q: str, a: str) -> dict:
    """独立诊断标志：每个信号单独判定，同一题项可同时命中多个（与主类互斥无关）。

    判据与 `chunk_diag.audit_items` 对齐（weak/q_multi/q_tail/q_tail_label/q_label/
    q_narr/a_bleed/a_ghost）；`classify_item` 复用同一份 flags，避免两处规则漂移。
    """
    q = q or ""
    a = a or ""
    qmarks = len(re.findall(r"[?？]", q))
    first_q = re.search(r"[?？]", q)
    tail = q[first_q.end():] if first_q else ""
    has_tail = len(tail) >= 10
    return {
        "weak": not C._heading_questionish(q),
        "q_multi": qmarks >= 2,
        "q_tail_label": bool(has_tail and D.RE_TAIL_MARK.search(tail)),
        "q_tail": has_tail,
        "q_label": bool(D.RE_LABEL.match(C.strip_bold(q.strip()))),
        "q_narr": bool(D.RE_NARR.search(q)),
        "a_bleed": bool(D.bleed_lines(a)),
        "a_ghost": bool(a.strip() and C._toc_ghost_answer(a)),
    }


def classify_item(it: dict) -> str | None:
    """按固定优先级给单个题项归类；不属于 8 类疑似错误返回 None。"""
    f = diagnostic_flags(it.get("q") or "", it.get("a") or "")
    if f["a_bleed"]:
        return "answer_bleed"
    if f["q_label"]:
        return "label_as_question"
    if f["q_narr"]:
        return "narrative_as_question"
    if f["a_ghost"]:
        return "ghost_answer"
    if f["q_tail_label"]:
        return "answer_marker_in_question"
    if f["q_multi"]:
        return "multi_question_merged"
    if f["q_tail"]:
        return "question_tail_text"
    if f["weak"]:
        return "weak_or_fragment_question"
    return None


def _qhash(q: str) -> str:
    return hashlib.sha256((q or "").strip().encode("utf-8")).hexdigest()[:16]


def _frozen_state(meta: dict, prod_text: str) -> tuple[str, str, str]:
    """返回 (状态, 当前 text_sha256, 冻结 text_sha256)：ok / stale / unfrozen。

    冻结哈希缺失记 unfrozen，与哈希不符记 stale；两者默认都不进入抽样池。
    """
    expected = meta.get("text_sha256") or ""
    current = chunk_gold._digest_text(prod_text)
    if not expected:
        return "unfrozen", current, expected
    return ("ok" if current == expected else "stale"), current, expected


def collect_candidates(conn, corpus_root: Path, manifest: dict, *,
                       allow_current_text: bool = False
                       ) -> tuple[list[dict], dict]:
    """遍历 dev_seed 文档，返回 (候选记录, 文档校验统计)。

    默认只采样 `text_sha256` 与 dev_seed 冻结值一致的文档；缺失记 unfrozen、
    不一致记 stale，均不进入抽样池。`allow_current_text=True` 时仍采样当前语料，
    但统计里保留 stale/unfrozen 计数，并在输出标记 `frozen_text=false`。
    """
    docs_meta = manifest.get("docs") or {}
    out: list[dict] = []
    stats = collections.Counter()
    doc_hashes: dict[str, dict] = {}
    for dh in sorted(docs_meta):
        meta = docs_meta[dh] or {}
        if meta.get("status") not in (None, "ok"):
            stats["docs_skipped_status"] += 1
            continue
        resolved = chunk_regress.resolve_text(conn, corpus_root, dh)
        prod_text = None
        if resolved is not None:
            try:
                prod_text = extract.text_of(resolved[2])
            except Exception:
                prod_text = None
        if prod_text is None:
            stats["docs_unresolved"] += 1
            continue
        state, current, expected = _frozen_state(meta, prod_text)
        stats[f"docs_{state}"] += 1
        doc_hashes[dh] = {"text_sha256": current, "expected_text_sha256": expected,
                          "frozen": state == "ok", "state": state}
        if state != "ok" and not allow_current_text:
            continue
        lines = prod_text.splitlines()
        # 2026-12-22 复核 P1-5：按文档算一次行首偏移，别让每个 item 都重扫全文
        # （`item_bounds` 缺省会自己 `line_starts(text)`，逐 item 调用是 O(N·L)）。
        starts = chunk_gold.line_starts(prod_text)
        v2 = C.chunk_v2(prod_text)
        for idx, it in enumerate(v2.get("items") or []):
            cat = classify_item(it)
            if not cat:
                continue
            q = it.get("q") or ""
            a = it.get("a") or ""
            start, _end = chunk_gold.item_bounds(prod_text, lines, it.get("span") or (0, 0),
                                                starts)
            out.append({
                "doc_hash": dh,
                "doc_shape_guess": meta.get("doc_shape_guess") or "",
                "item_index": idx,
                "line_start": start,
                "q_sha256": _qhash(q),
                "q_len": len(q),
                "a_len": len(a),
                "category": cat,
                "flags": diagnostic_flags(q, a),
                "q": q[:300],
                "a": a[:300],
            })
    summary_stats = {
        "docs_manifest": len(docs_meta),
        "docs_read": stats["docs_ok"] + stats["docs_stale"] + stats["docs_unfrozen"],
        "docs_frozen": stats["docs_ok"],
        "docs_stale": stats["docs_stale"],
        "docs_unfrozen": stats["docs_unfrozen"],
        "docs_unresolved": stats["docs_unresolved"],
        "docs_skipped_status": stats["docs_skipped_status"],
        "docs": doc_hashes,
    }
    return out, summary_stats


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
    ap.add_argument("--allow-current-text", action="store_true",
                    help="允许对当前语料重采样：不按 dev_seed 的 text_sha256 过滤，"
                         "输出标记 frozen_text=false（与冻结口径不可直接比较）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    conn = sqlite3.connect(kbdb.ro_uri(Path(args.db)), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cands, stats = collect_candidates(conn, Path(args.corpus_root), manifest,
                                          allow_current_text=args.allow_current_text)
    finally:
        conn.close()
    picked, summary = sample_and_summarize(cands, args.sample_size, args.seed)
    safe = {
        "schema": 1, "kind": "chunk_error_sample", "created_at": date.today().isoformat(),
        "method": "diagnostic_flag_priority_deterministic_sample",
        "seed": args.seed,
        "frozen_text": not args.allow_current_text,
        "manifest_docs": stats["docs_manifest"],
        "resolved_docs": stats["docs_read"],
        "docs_frozen": stats["docs_frozen"],
        "docs_stale": stats["docs_stale"],
        "docs_unfrozen": stats["docs_unfrozen"],
        "docs_unresolved": stats["docs_unresolved"],
        "docs_text_sha256": stats["docs"],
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
              f"(docs={stats['docs_read']}, stale={stats['docs_stale']}, "
              f"unfrozen={stats['docs_unfrozen']}) → {out}")
        if args.allow_current_text:
            print("     [warn] --allow-current-text：未按 dev_seed 冻结文本校验，"
                  "本次样本不可与冻结口径直接比较")
        print(f"     categories: {summary['sample_by_category']}")
        print(f"     top: {summary['top_category']} ({summary['top_count']})")
        print(f"     detail (含题干/答案片段，勿提交): {detail}")
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
