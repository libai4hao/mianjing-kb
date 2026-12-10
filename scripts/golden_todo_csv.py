"""金标清单的 CSV 双向通道：JSON ⇄ 表格，供人工填 gold。

`--golden-sample` / `--golden-export` 产出的 `golden_todo.json` 是嵌套 JSON，
500 条手改 JSON 极易坏（逗号、引号、转义）。本工具把它摊平成一张表，
填完再合回同构 JSON，交回 `--golden-load` 做唯一一次校验与落库。

用法：
    python scripts/golden_todo_csv.py --to-csv build/golden_todo.json \
        --out build/golden_todo.csv
    python scripts/golden_todo_csv.py --to-json build/golden_todo.csv \
        --src build/golden_todo.json --out build/golden_todo.json

设计口径：
- 只回填 gold 三列（topic_gold/qtype_gold/difficulty_gold），其余字段
  （qid/q_norm_hash/q_text/a_text/current）一律以 --src 的原 JSON 为准，
  表格里改了也不生效——避免手滑改写题干身份导致 q_norm_hash 对不上。
- 不预填任何"建议值"：金标是评测的 ground truth，工具填进去就等于自评。
  当前库里的 topic/qtype/difficulty 作为参照列输出，仅供人看。
- 合法性最终仍由 `batch_label.golden_load` 整批校验（空 topic_gold、
  qtype 不在 QTYPES、difficulty 非 1-5 整数都会整批拒绝）；本工具只做
  行级前置检查，把错误报在表格行号上，省得回灌时才炸。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

CSV_FIELDS = [
    "qid", "q_norm_hash", "source_dir",
    "current_topic", "current_qtype", "current_difficulty",
    "q_text",
    "topic_gold", "qtype_gold", "difficulty_gold",
]

# 从 --src 的 items 派生的只读列（表格里改这些不生效）
DERIVED_FIELDS = {"qid", "q_norm_hash", "source_dir", "current_topic",
                  "current_qtype", "current_difficulty", "q_text"}
GOLD_FIELDS = ("topic_gold", "qtype_gold", "difficulty_gold")

QTYPES = ("八股", "场景", "项目", "手撕")   # 与 batch_label.QTYPES 同值，前置提示用


def _squash(text: str) -> str:
    """表格里的题干压成单行：Excel 里多行单元格难筛难排序。"""
    return " ".join(str(text or "").split())


def to_csv(src: Path, out: Path) -> dict:
    data = json.loads(Path(src).read_text(encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"{src} 不是含 items 数组的 JSON 对象")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        for it in items:
            cur = it.get("current") or {}
            row = {
                "qid": it.get("qid", ""),
                "q_norm_hash": it.get("q_norm_hash", ""),
                "source_dir": it.get("source_dir", ""),
                "current_topic": cur.get("topic") or "",
                "current_qtype": cur.get("qtype") or "",
                "current_difficulty": cur.get("difficulty") if cur.get("difficulty") is not None else "",
                "q_text": _squash(it.get("q_text")),
                "topic_gold": it.get("topic_gold") or "",
                "qtype_gold": it.get("qtype_gold") or "",
                "difficulty_gold": it.get("difficulty_gold") if it.get("difficulty_gold") is not None else "",
            }
            w.writerow(row)
    return {"ok": True, "rows": len(items), "out": str(out)}


def _read_csv(path: Path) -> list[dict]:
    with Path(path).open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def to_json(csv_path: Path, src: Path, out: Path, *, allow_partial: bool = False) -> dict:
    """把表格里的 gold 三列合回 --src 的 items，保持其余字段原样。

    allow_partial=False 时任何未填/非法行都整批拒绝（与 golden_load 同口径），
    错误按表格行号（含表头，即 Excel 行号）报出来。
    """
    src_data = json.loads(Path(src).read_text(encoding="utf-8"))
    items = src_data.get("items") if isinstance(src_data, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"{src} 不是含 items 数组的 JSON 对象")
    by_hash = {}
    for it in items:
        h = str(it.get("q_norm_hash") or "").strip()
        if not h:
            raise ValueError("--src 中存在 q_norm_hash 为空的条目")
        by_hash[h] = it

    rows = _read_csv(csv_path)
    errs: list[str] = []
    seen: dict[str, int] = {}
    filled = 0
    for n, row in enumerate(rows, start=2):     # start=2：表头在 Excel 第 1 行
        h = (row.get("q_norm_hash") or "").strip()
        if not h:
            errs.append(f"第 {n} 行：q_norm_hash 为空")
            continue
        if h in seen:
            errs.append(f"第 {n} 行：q_norm_hash 与第 {seen[h]} 行重复")
            continue
        seen[h] = n
        it = by_hash.get(h)
        if it is None:
            errs.append(f"第 {n} 行：q_norm_hash={h} 不在 --src 清单中（表格与清单不同版本？）")
            continue
        tg = (row.get("topic_gold") or "").strip()
        qg = (row.get("qtype_gold") or "").strip()
        dg_raw = str(row.get("difficulty_gold") or "").strip()
        if not tg:
            if not allow_partial:
                errs.append(f"第 {n} 行：topic_gold 为空")
            continue
        if qg and qg not in QTYPES:
            errs.append(f"第 {n} 行：qtype_gold={qg!r} 非法（允许 {'/'.join(QTYPES)} 或留空）")
            continue
        dg = None
        if dg_raw:
            if not dg_raw.isdigit() or not 1 <= int(dg_raw) <= 5:
                errs.append(f"第 {n} 行：difficulty_gold={dg_raw!r} 非法（1-5 或留空）")
                continue
            dg = int(dg_raw)
        it["topic_gold"] = tg
        if qg:
            it["qtype_gold"] = qg
        if dg is not None:
            it["difficulty_gold"] = dg
        filled += 1

    if errs:
        return {"ok": False, "rejected": len(errs), "errors": errs[:15],
                "note": "整批拒绝（与 --golden-load 同口径）——修正后重跑；"
                        "只想先落已填部分用 --allow-partial"}

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(src_data, dict):
        out.write_text(json.dumps(src_data, ensure_ascii=False, indent=1),
                       encoding="utf-8")
    else:
        out.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
    return {"ok": True, "rows": len(rows), "filled": filled, "out": str(out),
            "next": f"python -m mianjing_kb.batch_label --golden-load {out}"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="金标清单 JSON ⇄ CSV 双向转换")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--to-csv", metavar="JSON", help="清单 JSON → 表格（utf-8-sig，Excel 直开）")
    g.add_argument("--to-json", metavar="CSV", help="填好的表格 → 合回清单 JSON")
    ap.add_argument("--out", required=True, help="输出路径")
    ap.add_argument("--src", help="--to-json 的原始清单 JSON（gold 三列之外的字段以它为准）")
    ap.add_argument("--allow-partial", action="store_true",
                    help="--to-json 时允许部分行未填（默认整批拒绝）")
    args = ap.parse_args(argv)

    try:
        if args.to_csv:
            res = to_csv(Path(args.to_csv), Path(args.out))
        else:
            if not args.src:
                ap.error("--to-json 需要 --src 原始清单 JSON")
            res = to_json(Path(args.to_json), Path(args.src), Path(args.out),
                          allow_partial=args.allow_partial)
    except (OSError, ValueError) as ex:
        print(json.dumps({"ok": False, "err": str(ex)}, ensure_ascii=False, indent=1))
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
