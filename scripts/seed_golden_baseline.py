# -*- coding: utf-8 -*-
"""从现网库只读重跑 Golden Query，初始化/重建 G9 回归基线 `build/golden_baseline.json`。

适用场景：首次接入回归门时线上还没有基线，或金标集大改/通道升级后需要按当前已发布状态重建。
只读评测（search._con 以 mode=ro 打开），写出的只有基线 JSON；验证逻辑与 G9 一致：
未全审 / 存在 stale 或 hidden 期望 / Recall@5 低于 0.40 一律拒绝写基线。

用法：
  python scripts/seed_golden_baseline.py [--db <面经库.db>] [--out <build/golden_baseline.json>]
      [--mode auto|kw|hybrid|vec] [--force] [--note "说明"] [--anchor]

`--anchor` 写固定锚点基线 `build/golden_anchor.json`（累计漂移比较用，只在有意重置时重建）；
`--rebase-anchor` 显式重建固定锚点（等价 `--anchor --force`，必须配 `--note` 写明重建原因留痕）；
基线与锚点都会记录金标文件 sha256，金标集变更后判不可比，避免同名 query 硬比。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mianjing_kb import eval_retrieval as ER  # noqa: E402
from mianjing_kb import golden_regress as GR  # noqa: E402
from mianjing_kb.kb import config  # noqa: E402
from mianjing_kb.refresh import GOLDEN_MIN_RECALL  # noqa: E402


def detect_mode(db: Path) -> str:
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        has_vec = con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='vec_questions'").fetchone()
    finally:
        con.close()
    return "hybrid" if has_vec else "kw"


def validate_result(res: dict, min_recall: float = GOLDEN_MIN_RECALL) -> list[str]:
    """与 refresh.g9_golden_queries 同一口径的基线写入前校验；返回失败原因列表。"""
    fails: list[str] = []
    queries = res.get("queries") or 0
    reviewed = res.get("reviewed_count") or 0
    if reviewed < queries:
        fails.append(f"Golden Query 尚未全量人工审核：{reviewed}/{queries}")
    stale = res.get("stale_expectations") or []
    if stale:
        fails.append(f"{len(stale)} 个金标期望项已不在库内（stale）")
    hidden = res.get("hidden_expectations") or []
    if hidden:
        fails.append(f"{len(hidden)} 个金标期望项被检索可见性过滤隐藏（hidden）")
    recall = res.get("recall_at_5")
    if recall is None or recall < min_recall:
        fails.append(f"Recall@5 {recall} < {min_recall}")
    if res.get("mode") == "hybrid" and res.get("refusal_false_sufficient"):
        fails.append("弃答回归：" + "；".join(str(q) for q in res["refusal_false_sufficient"][:3])
                     + " 未判 insufficient")
    return fails


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="从现网库只读重跑 Golden Query，初始化 G9 回归基线")
    ap.add_argument("--db", default=str(Path(config.BUILD_DIR) / "面经库.db"))
    ap.add_argument("--golden", default=str(ROOT / "eval" / "golden_queries.yaml"))
    ap.add_argument("--out", default=None,
                    help="默认 build/golden_baseline.json；--anchor 时为 build/golden_anchor.json")
    ap.add_argument("--mode", choices=["auto", "kw", "hybrid", "vec"], default="auto")
    ap.add_argument("--force", action="store_true", help="已有基线时也覆盖")
    ap.add_argument("--anchor", action="store_true",
                    help="写固定锚点基线 golden_anchor.json（累计漂移比较用；只在有意重置时重建）")
    ap.add_argument("--rebase-anchor", action="store_true",
                    help="显式重建固定锚点（等价 --anchor --force；必须配 --note 写明原因留痕）")
    ap.add_argument("--note", default="", help="写入基线的备注")
    args = ap.parse_args(argv)

    if args.rebase_anchor:
        args.anchor = True
        args.force = True
        if not args.note.strip():
            print(json.dumps({"error": "--rebase-anchor 必须配 --note 写明重建原因（留痕）"},
                             ensure_ascii=False))
            return 2
    db = Path(args.db)
    golden = Path(args.golden)
    out = Path(args.out) if args.out else Path(config.BUILD_DIR) / (
        GR.ANCHOR_BASELINE_NAME if args.anchor else GR.DEFAULT_BASELINE_NAME)
    if not db.exists():
        print(json.dumps({"error": f"库不存在：{db}"}, ensure_ascii=False))
        return 2
    if not golden.exists():
        print(json.dumps({"error": f"金标不存在：{golden}"}, ensure_ascii=False))
        return 2
    if out.exists() and not args.force:
        print(json.dumps({"error": f"基线已存在：{out}（确认重建请加 --force）"},
                         ensure_ascii=False))
        return 2

    mode = detect_mode(db) if args.mode == "auto" else args.mode
    try:
        res = ER.evaluate_golden(db, ER.load_queries(golden), k=10, mode=mode)
    except Exception as ex:  # noqa: BLE001
        print(json.dumps({"error": f"{type(ex).__name__}: {ex}", "mode": mode},
                         ensure_ascii=False))
        return 2
    fails = validate_result(res)
    if fails:
        print(json.dumps({"error": "G9 校验未通过，未写基线", "fails": fails, "mode": mode,
                          "recall_at_5": res.get("recall_at_5"),
                          "reviewed_count": res.get("reviewed_count")},
                         ensure_ascii=False, indent=1))
        return 1
    pq = GR.per_query_recalls(res)
    note = args.note or f"seeded from {db.name} ({mode})"
    GR.save_baseline(out, pq, mode, note=note, golden_sha=GR.golden_sha256(golden),
                     refusal=GR.extract_refusal(res))
    payload = {
        "out": str(out), "mode": mode, "queries": len(pq),
        "recall_at_5": res.get("recall_at_5"),
        "mean_per_query": round(sum(pq.values()) / len(pq), 4) if pq else None,
        "refusal": GR.extract_refusal(res),
        "note": note,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
