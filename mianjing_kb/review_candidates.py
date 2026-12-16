# -*- coding: utf-8 -*-
"""P13（2026-12-16）：`ok` 候选导出规则收窄与按 `q_norm_hash` 聚合。

背景：旧候选池把 `conv_start`（口语/过渡开头）整批纳入，684 条里 158 条几乎都是
正常问句；`hint_*` 与 `old_shortlist` 混在同一主清单中，且同一归一题干跨文档重复
出现时重复占行。本模块把候选筛选规则集中成可测试的纯函数：

- `conv_start`：只有**不像问句**的过渡开头才进候选；像问句的降级为普通 ok 题；
- `hint_*`：只作为提示列，不单独构成主候选；
- 主候选按 `q_norm_hash` 聚合为一行，保留代表 qid 与同 hash 其它 qid。

用法（只读，不改库）：
    python -m mianjing_kb.review_candidates \
        --input-csv <旧候选清单.csv> --db <kb.sqlite> \
        --out-csv <shadow_candidates.csv> --out-summary <shadow_summary.json>
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

CONV_START_RE = re.compile(
    r"^(?:那么|那|接下来|然后|我们|这里|所以|首先|最后|其实|另外|此外|"
    r"可以看到|可以看到|先说|再说说|再说一下|首先思考|我们来|我们先|我们看看)"
)
ASK_RE = re.compile(
    r"[?？]|什么|如何|为什么|怎么|哪|区别|是否|能否|作用|原理|"
    r"说说|讲讲|介绍|谈谈|请|求|写|实现|多少|几个|吗|呢"
)
HINT_FLAGS = ("hint_punc_noask", "hint_colon_noask")


def is_question_like(text: str | None) -> bool:
    """粗判是否为问句/祈使题干；只用于避免把 `conv_start` 的误召当候选。"""
    return bool(ASK_RE.search(str(text or "")))


def starts_conversational(text: str | None) -> bool:
    """是否以口语/过渡词开头（只判开头，避免正文中的“那么”误命中）。"""
    return bool(CONV_START_RE.match(str(text or "").strip()))


def _flags_of(row: dict) -> set[str]:
    raw = str(row.get("flags") or "")
    return {x.strip() for x in raw.split(";") if x.strip()}


def evaluate_row(row: dict) -> dict:
    """返回单行旧候选的新判定：`candidate` / `hint_only` / `dropped`。"""
    flags = _flags_of(row)
    q_text = str(row.get("q_text") or "")
    hints = sorted(flags & set(HINT_FLAGS))
    reasons: list[str] = []

    # old_shortlist 是历史短名单的存量候选，本轮保留为主候选（仍需人工复核）。
    if "old_shortlist" in flags:
        reasons.append("legacy_shortlist")
    # conv_start 必须补问句判断：像问句的正常题不再进候选。
    if "conv_start" in flags and starts_conversational(q_text):
        if not is_question_like(q_text):
            reasons.append("conv_start_non_question")
    # 若 conv_start 行同时带 old_shortlist，仍由 old_shortlist 保留；hint_* 只作提示。
    if reasons:
        return {"decision": "candidate", "reasons": reasons, "hint_flags": hints}
    if hints:
        return {"decision": "hint_only", "reasons": hints, "hint_flags": hints}
    if "conv_start" in flags:
        return {"decision": "dropped", "reasons": ["conv_start_question_like"], "hint_flags": hints}
    return {"decision": "dropped", "reasons": ["other"], "hint_flags": hints}


def _pick_rep(rows: list[dict], source_docs: set[str] | None = None) -> dict:
    """同 hash 选代表：已登记源优先 → 源答案优先 → qid 小优先。"""
    source_docs = source_docs or set()

    def key(r: dict):
        return (
            0 if str(r.get("doc_hash") or "") in source_docs else 1,
            0 if str(r.get("answer_source") or "") != "llm" else 1,
            int(r.get("qid") or 0),
        )

    return min(rows, key=key)


def select_candidates(rows: list[dict], qnorm_by_qid: dict[int, str] | None = None,
                      source_docs: set[str] | None = None) -> dict:
    """对旧候选行执行新规则并按 q_norm_hash 聚合。

    `qnorm_by_qid` 可从 DB 注入；若缺失则要求行内已有 `q_norm_hash`，否则退回 qid。
    """
    qnorm_by_qid = qnorm_by_qid or {}
    primary: list[dict] = []
    hints: list[dict] = []
    dropped: list[dict] = []
    for r in rows:
        ev = evaluate_row(r)
        out = {**r, "new_reasons": ";".join(ev["reasons"]),
               "hint_flags": ";".join(ev["hint_flags"])}
        if ev["decision"] == "candidate":
            qid = int(r["qid"])
            out["q_norm_hash"] = (qnorm_by_qid.get(qid) or r.get("q_norm_hash")
                                  or f"qid:{qid}")
            primary.append(out)
        elif ev["decision"] == "hint_only":
            hints.append(out)
        else:
            dropped.append(out)

    groups: dict[str, list[dict]] = defaultdict(list)
    for r in primary:
        groups[r["q_norm_hash"]].append(r)

    aggregated: list[dict] = []
    for h, rs in groups.items():
        rep = dict(_pick_rep(rs, source_docs))
        rep["dup_count"] = len(rs)
        rep["group_qids"] = "|".join(str(x["qid"]) for x in sorted(rs, key=lambda x: int(x["qid"])))
        rep["merged_reasons"] = ";".join(sorted({x["new_reasons"] for x in rs if x.get("new_reasons")}))
        rep["merged_hints"] = ";".join(sorted({x["hint_flags"] for x in rs if x.get("hint_flags")}))
        aggregated.append(rep)
    aggregated.sort(key=lambda x: (-int(x.get("dup_count") or 1), int(x["qid"])))
    return {"candidates": aggregated, "hints": hints, "dropped": dropped,
            "counts": {"input": len(rows), "candidate_groups": len(aggregated),
                       "candidate_rows": len(primary), "hint_only": len(hints),
                       "dropped": len(dropped)}}


def _write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ok 候选规则收窄影子导出（只读）")
    ap.add_argument("--input-csv", required=True, help="旧候选清单 CSV（带 flags/q_text/doc_hash/answer_source）")
    ap.add_argument("--db", default=None, help="kb.sqlite（只读，用于补 q_norm_hash 与已登记源集合）")
    ap.add_argument("--out-csv", required=True)
    ap.add_argument("--out-summary", required=True)
    args = ap.parse_args(argv)

    with open(args.input_csv, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    qnorm: dict[int, str] = {}
    source_docs: set[str] = set()
    if args.db:
        con = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
        qids = [int(r["qid"]) for r in rows]
        if qids:
            ph = ",".join("?" * len(qids))
            qnorm = {r[0]: r[1] for r in con.execute(
                f"SELECT qid, q_norm_hash FROM questions WHERE qid IN ({ph})", qids)}
        try:
            source_docs = {r[0] for r in con.execute("SELECT doc_hash FROM source_documents")}
        except sqlite3.OperationalError:
            source_docs = set()          # 线上检索库无 source_documents，仅用于代表排序，可缺省
        con.close()

    result = select_candidates(rows, qnorm, source_docs)
    base_cols = ["qid", "doc_hash", "doc", "seq", "answer_source", "flags", "q_norm_hash",
                 "dup_count", "group_qids", "new_reasons", "merged_reasons", "merged_hints",
                 "hint_flags", "q_text", "a_head"]
    _write_csv(Path(args.out_csv), result["candidates"], base_cols)
    _write_csv(Path(args.out_csv).with_name(Path(args.out_csv).stem + "_hints.csv"),
               result["hints"], base_cols)
    summary = result["counts"]
    summary["legacy_flag_counts"] = {}
    for r in rows:
        for fl in _flags_of(r):
            summary["legacy_flag_counts"][fl] = summary["legacy_flag_counts"].get(fl, 0) + 1
    Path(args.out_summary).write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
