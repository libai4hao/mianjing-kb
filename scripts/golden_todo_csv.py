"""金标清单的 CSV 双向通道：JSON ⇄ 表格，供人工填 gold。

`--golden-sample` / `--golden-export` 产出的 `golden_todo.json` 是嵌套 JSON，
500 条手改 JSON 极易坏（逗号、引号、转义）。本工具把它摊平成一张表，
填完再合回同构 JSON，交回 `--golden-load` 做唯一一次校验与落库
（2026-12-22 起回灌必须显式带 `--annotator <写库主体>`，输出的 `next` 已含该占位符）。

用法：
    python scripts/golden_todo_csv.py --to-csv build/golden_todo.json \
        --out build/golden_todo.csv
    python scripts/golden_todo_csv.py --to-csv build/golden_todo.json \
        --split 100 --out build/golden_batches      # 分批人工填（每批 100 行）
    python scripts/golden_todo_csv.py --to-json build/golden_batches \
        --src build/golden_todo.json --out build/golden_todo.json   # 目录一次合并

设计口径：
- 只回填 verdict 三列（topic_verdict/qtype_verdict/difficulty_verdict，取值
  agree/disagree/skip 或留空）与 gold 三列，其余字段
  （qid/q_norm_hash/q_text/a_text/current）一律以 --src 的原 JSON 为准，
  表格里改了也不生效——避免手滑改写题干身份导致 q_norm_hash 对不上。
- 不预填任何"建议值"：金标是评测的 ground truth，工具填进去就等于自评。
  当前库里的 topic/qtype/difficulty 作为参照列输出，仅供人看；
  `blind=1` 的行不输出参照列（标注时不应看到模型预测，docs/68 §6.3⑤）。
- 三态口径：agree 不用填 gold（回灌时按 hash 取库内当前标签），
  disagree 必须填一个与当前预测不同的 gold，skip 不入库也不进分母。
- 参照列取库内值，不取清单快照（docs/68 §9.3① 选 A）：`agree` 在回灌时比的是
  `questions` 里的**当前**标签，而 `golden_todo.json` 的 `current` 是导出那一刻的快照，
  题干重打标后两者会漂移（实测 120 条里 12 条）。表格里看到的必须等于回灌时比对的，
  否则"预测 + agree"会被读成"确认了表上那个值"。
  库路径默认 `$KB_BUILD_DIR/kb.sqlite`，也可 `--to-csv ... --db <路径>`；
  找不到库时退回清单快照，并在输出的 `current_source` / `drift` 里写明。
  漂移本身不吞掉：`drift` 给计数与 qid 明细，供回灌报告留证。
- 合法性最终仍由 `batch_label.golden_load` 整批校验（空 topic_gold、
  qtype 不在 QTYPES、difficulty 非 1-5 整数、盲标 agree、skip 超 10% 都会整批拒绝）；
  本工具只做行级前置检查，把错误报在表格行号上，省得回灌时才炸。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
from pathlib import Path

CSV_FIELDS = [
    "qid", "q_norm_hash", "source_dir", "blind",
    "current_topic", "current_qtype", "current_difficulty",
    "q_text",
    "topic_verdict", "topic_gold",
    "qtype_verdict", "qtype_gold",
    "difficulty_verdict", "difficulty_gold",
]

# 从 --src 的 items 派生的只读列（表格里改这些不生效）
DERIVED_FIELDS = {"qid", "q_norm_hash", "source_dir", "blind", "current_topic",
                  "current_qtype", "current_difficulty", "q_text"}
GOLD_FIELDS = ("topic_gold", "qtype_gold", "difficulty_gold")
VERDICT_FIELDS = ("topic_verdict", "qtype_verdict", "difficulty_verdict")
VERDICTS = ("agree", "disagree", "skip", "keep")   # keep：覆盖时保留该维既有 gold（T97）

QTYPES = ("八股", "算法", "HR", "场景", "项目")   # 与 batch_label.QTYPES 同值，前置提示用


def _squash(text: str) -> str:
    """表格里的题干压成单行：Excel 里多行单元格难筛难排序。"""
    return " ".join(str(text or "").split())


def default_db_path() -> Path | None:
    """`$KB_BUILD_DIR/kb.sqlite`——与 `mianjing_kb.kb.config` 同一口径，不存在则 None。"""
    root = os.environ.get("KB_BUILD_DIR") or ""
    if not root:
        return None
    p = Path(root) / "kb.sqlite"
    return p if p.is_file() else None


def load_current(db_path: Path) -> tuple[dict, dict]:
    """库内当前标签：q_norm_hash → (topic, qtype, difficulty)，口径与 `golden_load` 一致。

    `questions` 是**按文档**存的，同一 `q_norm_hash` 可能有多行（生产实测 21,436 行 / 12,162 个
    hash，5,199 组重复），`golden_load` 用 `WHERE q_norm_hash=? LIMIT 1` 取到的就是扫描到的
    第一行（= rowid 最小那行）。这里必须按同一口径取，否则表格里的参照列与回灌时比对的不是
    同一行——那正是"表上看着对、回灌判错"的来源。
    顺手把"同 hash 多行且标签不一致"的组数报出来（`conflict`）：这些行的金标天然不可判。
    """
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT q_norm_hash, topic, qtype, difficulty FROM questions"
            " WHERE rowid IN (SELECT min(rowid) FROM questions GROUP BY q_norm_hash)"
        ).fetchall()
        multi = conn.execute(
            "SELECT count(*) FROM (SELECT q_norm_hash FROM questions GROUP BY 1 HAVING count(*)>1)"
        ).fetchone()[0]
        conflict = {h: n for h, n in conn.execute(
            "SELECT q_norm_hash, count(DISTINCT coalesce(topic,'') || '|' || coalesce(qtype,'')"
            " || '|' || coalesce(difficulty,'')) FROM questions GROUP BY q_norm_hash"
            " HAVING count(*)>1 AND count(DISTINCT coalesce(topic,'') || '|' ||"
            " coalesce(qtype,'') || '|' || coalesce(difficulty,'')) > 1")}
    finally:
        conn.close()
    labels = {h: (t or "", q or "", d) for h, t, q, d in rows}
    return labels, {"dup_hash_groups": multi, "conflict_hash_groups": len(conflict),
                    "conflict_hashes": sorted(conflict)[:20]}


def _rows(items: list, db: dict | None = None, db_meta: dict | None = None) -> tuple[list[dict], dict]:
    """摊平成表格行。db 给了就用库内值填 current_*，并把与快照的差异记进 drift。"""
    rows, drifted, missing = [], [], []
    for it in items:
        blind = bool(it.get("blind"))
        snap = it.get("current") or {}
        h = str(it.get("q_norm_hash") or "").strip()
        live = db.get(h) if db is not None else None
        cur_topic = live[0] if live else (snap.get("topic") or "")
        cur_qtype = live[1] if live else (snap.get("qtype") or "")
        cur_diff = (live[2] if live else snap.get("difficulty"))
        if db is not None and live is None:
            missing.append(it.get("qid"))
        if db is not None and live is not None and not blind:
            if (cur_topic, cur_qtype, cur_diff) != (snap.get("topic") or "",
                                                    snap.get("qtype") or "",
                                                    snap.get("difficulty")):
                drifted.append(it.get("qid"))
        rows.append({
            "qid": it.get("qid", ""),
            "q_norm_hash": it.get("q_norm_hash", ""),
            "source_dir": it.get("source_dir", ""),
            "blind": "1" if blind else "",
            # 盲标行不给 current_*：标注时不能看到模型预测（docs/68 §6.3⑤）。
            "current_topic": "" if blind else cur_topic,
            "current_qtype": "" if blind else cur_qtype,
            "current_difficulty": ("" if blind else
                                   (cur_diff if cur_diff is not None else "")),
            "q_text": _squash(it.get("q_text")),
            "topic_verdict": it.get("topic_verdict") or "",
            "topic_gold": it.get("topic_gold") or "",
            "qtype_verdict": it.get("qtype_verdict") or "",
            "qtype_gold": it.get("qtype_gold") or "",
            "difficulty_verdict": it.get("difficulty_verdict") or "",
            "difficulty_gold": it.get("difficulty_gold") if it.get("difficulty_gold") is not None else "",
        })
    meta = {"current_source": "db" if db is not None else "snapshot",
            "drift": len(drifted), "drift_qids": drifted[:20],
            "db_missing": len(missing), "db_missing_qids": missing[:20]}
    if db_meta:
        meta.update(db_meta)
    return rows, meta


def _write_sheet(rows: list[dict], out: Path) -> int:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def to_csv(src: Path, out: Path, db_path: Path | None = None) -> dict:
    data = json.loads(Path(src).read_text(encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"{src} 不是含 items 数组的 JSON 对象")
    out = Path(out)
    labels, db_meta = load_current(db_path) if db_path else ({}, None)
    rows, meta = _rows(items, labels if db_path else None, db_meta)
    return {"ok": True, "rows": _write_sheet(rows, out), "out": str(out), **meta}


def to_csv_batches(src: Path, out_dir: Path, size: int, db_path: Path | None = None) -> dict:
    """把清单按原顺序切成 size 行一批的表格，落 out_dir（人工分批填用）。

    顺序不动、哈希不重复，每批都是可直接回灌的独立表格；填完用
    `--to-json <目录>` 一次合并，或逐批 `--allow-partial` 先落。
    """
    if size <= 0:
        raise ValueError("--split 必须是正整数")
    data = json.loads(Path(src).read_text(encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"{src} 不是含 items 数组的 JSON 对象")
    db, db_meta = load_current(db_path) if db_path else ({}, None)
    rows, meta = _rows(items, db if db_path else None, db_meta)
    out_dir = Path(out_dir)
    files = []
    for i in range(0, len(rows), size):
        chunk = rows[i:i + size]
        name = f"{Path(src).stem}-{i // size + 1:02d}.csv"
        path = out_dir / name
        n = _write_sheet(chunk, path)
        files.append({"file": name, "rows": n, "from": i + 1, "to": i + n})
    return {"ok": True, "rows": len(rows), "batches": len(files),
            "dir": str(out_dir), "files": files, **meta}


def _read_csv(path: Path) -> list[dict]:
    with Path(path).open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _sheet_files(path: Path) -> list[Path]:
    """单个 CSV，或"分批目录"（`--split` 的产物）里按名字排序的 *.csv。"""
    p = Path(path)
    if p.is_dir():
        files = sorted(p.glob("*.csv"))
        if not files:
            raise ValueError(f"{p} 目录下没有 *.csv")
        return files
    return [p]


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

    files = _sheet_files(csv_path)
    multi = len(files) > 1 or Path(csv_path).is_dir()
    errs: list[str] = []
    seen: dict[str, str] = {}
    filled = 0
    total = 0
    for sheet in files:
        for n, row in enumerate(_read_csv(sheet), start=2):   # start=2：表头在 Excel 第 1 行
            total += 1
            where = f"{sheet.name} 第 {n} 行" if multi else f"第 {n} 行"
            h = (row.get("q_norm_hash") or "").strip()
            if not h:
                errs.append(f"{where}：q_norm_hash 为空")
                continue
            if h in seen:
                errs.append(f"{where}：q_norm_hash 与 {seen[h]} 重复")
                continue
            seen[h] = where
            it = by_hash.get(h)
            if it is None:
                errs.append(f"{where}：q_norm_hash={h} 不在 --src 清单中（表格与清单不同版本？）")
                continue
            blind = bool(it.get("blind"))
            tv = (row.get("topic_verdict") or "").strip().lower()
            qv = (row.get("qtype_verdict") or "").strip().lower()
            dv = (row.get("difficulty_verdict") or "").strip().lower()
            bad = [name for name, v in (("topic_verdict", tv), ("qtype_verdict", qv),
                                        ("difficulty_verdict", dv))
                   if v and v not in VERDICTS]
            if bad:
                errs.append(f"{where}：{bad[0]} 非法（允许 {'/'.join(VERDICTS)} 或留空）")
                continue
            if blind and "agree" in (tv, qv, dv):
                errs.append(f"{where}：盲标行不能 agree（标注时不应看到预测）")
                continue
            tg = (row.get("topic_gold") or "").strip()
            qg = (row.get("qtype_gold") or "").strip()
            dg_raw = str(row.get("difficulty_gold") or "").strip()
            # agree / skip / keep 不需要填 gold：agree 回灌时按 hash 取库内当前标签，
            # keep 保留既有金标（T97：只改一维，其余两维不动）
            if tv not in ("agree", "skip", "keep") and not tg:
                if not allow_partial:
                    errs.append(f"{where}：topic_gold 为空（topic_verdict={tv or '未填'}）")
                continue
            if qg and qg not in QTYPES:
                errs.append(f"{where}：qtype_gold={qg!r} 非法（允许 {'/'.join(QTYPES)} 或留空）")
                continue
            dg = None
            if dg_raw:
                if not dg_raw.isdigit() or not 1 <= int(dg_raw) <= 5:
                    errs.append(f"{where}：difficulty_gold={dg_raw!r} 非法（1-5 或留空）")
                    continue
                dg = int(dg_raw)
            it["topic_verdict"] = tv
            it["qtype_verdict"] = qv
            it["difficulty_verdict"] = dv
            it["topic_gold"] = tg
            it["qtype_gold"] = qg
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
    return {"ok": True, "rows": total, "filled": filled, "out": str(out),
            "sheets": len(files),
            "next": (f"python -m mianjing_kb.batch_label --golden-load {out} "
                     "--annotator <写库主体>")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="金标清单 JSON ⇄ CSV 双向转换")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--to-csv", metavar="JSON", help="清单 JSON → 表格（utf-8-sig，Excel 直开）")
    g.add_argument("--to-json", metavar="CSV_OR_DIR",
                   help="填好的表格 → 合回清单 JSON（可传 --split 产出的目录，一次合并）")
    ap.add_argument("--out", required=True, help="输出路径（--split 时是输出目录）")
    ap.add_argument("--src", help="--to-json 的原始清单 JSON（gold 三列之外的字段以它为准）")
    ap.add_argument("--allow-partial", action="store_true",
                    help="--to-json 时允许部分行未填（默认整批拒绝）")
    ap.add_argument("--split", type=int, metavar="N",
                    help="--to-csv 时按原顺序切成每批 N 行，落到 --out 目录（人工分批填）")
    ap.add_argument("--db", metavar="PATH",
                    help="--to-csv 时用库内当前标签填参照列（默认 $KB_BUILD_DIR/kb.sqlite）")
    args = ap.parse_args(argv)

    try:
        if args.to_csv:
            db_path = Path(args.db) if args.db else default_db_path()
            if db_path is not None and not Path(db_path).is_file():
                raise ValueError(f"--db 指向的库不存在：{db_path}")
            if args.split:
                res = to_csv_batches(Path(args.to_csv), Path(args.out), args.split, db_path)
            else:
                res = to_csv(Path(args.to_csv), Path(args.out), db_path)
            if db_path is None:
                res["note"] = ("没找到库（$KB_BUILD_DIR/kb.sqlite），参照列退回清单快照；"
                               "agree 回灌时比的仍是库内值，两者可能已漂移")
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
