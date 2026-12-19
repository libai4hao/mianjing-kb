# -*- coding: utf-8 -*-
"""repair_answer_stem 落库后的只读抽检（对照 pinned 备份）。

做三件事：
1. 找出被修复的题（a_text 前后不同），把「前缀剥离」类按风险标记分出来：
   - short_q       题干很短（常见于面经清单里只有一个关键词的题），`HashMap：是……` 这类答案可能被误剥；
   - no_qmark      题干不带问号，更像标题/关键词而不是问句；
   - short_rest    剥离后答案过短（默认 <10 字），可能把有效答案剥没了；
   - trusted_src   答案来源为模型补答等非原文赛道（answer_source 命中 --trusted-sources，默认 llm/llm_unverified），改动没有审计痕迹；
   - overlay_hit   q_key 在 answer_overlay 里，下次重抽会被覆盖表套回。
2. 扫描 answer_overlay：凡覆盖行 a_text 仍以题干开头的，下次 `extract` 会把污染带回来；
   同时核对 a_text_sha256 是否仍与库内 a_text 自洽。
3. 输出 CSV（utf-8-sig，Excel 直接开）：全部高风险行 + 按题干长度分层的随机样本，供人工逐条核对。

只读：两个库都以 mode=ro 打开，不写库、不写备份。

用法：
  python scripts/audit_stem_repair.py --before <pinned备份.db> --after <当前kb.sqlite> \
      --out build/stem_repair_audit.csv [--sample 60] [--seed 1] [--short-q 8] [--min-rest 10]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import sqlite3
import sys
from pathlib import Path

SEP = "\n\r:："
# 与 docs/72 的 questions.answer_source 枚举对齐：'' 为原文答案，llm_unverified/llm 为模型补答
# （带生成答案、无提取审计痕迹），llm_refused/llm_error 无答案。新增人工来源命名时同步此默认。
DEFAULT_TRUSTED_SOURCES = "llm,llm_unverified"


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _cols(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def _load(con: sqlite3.Connection) -> dict[int, dict]:
    cols = _cols(con, "questions")
    pick = ["qid", "doc_hash", "q_text", "a_text"]
    for opt in ("q_key", "answer_state", "answer_source"):
        if opt in cols:
            pick.append(opt)
    rows = con.execute(f"SELECT {', '.join(pick)} FROM questions").fetchall()
    out = {}
    for r in rows:
        d = {k: (r[k] if r[k] is not None else "") for k in pick}
        out[d["qid"]] = d
    return out


def classify_change(q_text: str, before: str, after: str) -> str | None:
    """返回 ghost / prefix / other；没变返回 None。"""
    if (before or "") == (after or ""):
        return None
    q, b, a = (q_text or "").strip(), (before or "").strip(), (after or "").strip()
    if q and b == q and not a:
        return "ghost"
    if q and b.startswith(q) and b[len(q):len(q) + 1] and b[len(q)] in SEP:
        return "prefix"
    return "other"


def risk_flags(row: dict, *, short_q: int, min_rest: int, trusted: set[str],
               overlay_keys: set[str]) -> list[str]:
    flags = []
    q = (row["q_text"] or "").strip()
    if len(q) <= short_q:
        flags.append("short_q")
    if not any(c in q for c in "?？"):
        flags.append("no_qmark")
    if len((row["a_after"] or "").strip()) < min_rest:
        flags.append("short_rest")
    if row.get("answer_source", "") in trusted:
        flags.append("trusted_src")
    if row.get("q_key") and row["q_key"] in overlay_keys:
        flags.append("overlay_hit")
    return flags


def overlay_polluted(con: sqlite3.Connection, qtext_by_key: dict[str, str]) -> list[dict]:
    """覆盖表里 a_text 仍以对应题干开头的行（下次重抽会把污染套回）。"""
    if not _has_table(con, "answer_overlay"):
        return []
    out = []
    for r in con.execute("SELECT q_key, a_text FROM answer_overlay"):
        q = (qtext_by_key.get(r["q_key"]) or "").strip()
        a = (r["a_text"] or "").strip()
        if q and a and (a == q or (a.startswith(q) and len(a) > len(q) and a[len(q)] in SEP)):
            out.append({"q_key": r["q_key"], "q_text": q[:60], "a_head": a[:60]})
    return out


def overlay_sha_mismatch(con: sqlite3.Connection) -> list[dict]:
    """覆盖表 a_text_sha256 与 a_text 不自洽的行（修复后计划值可能没同步）。"""
    if not _has_table(con, "answer_overlay") or "a_text_sha256" not in _cols(con, "answer_overlay"):
        return []
    out = []
    for r in con.execute("SELECT q_key, a_text, a_text_sha256 FROM answer_overlay"):
        a = r["a_text"] or ""
        sha = hashlib.sha256(a.encode("utf-8")).hexdigest()
        if (r["a_text_sha256"] or "") != sha:
            out.append({"q_key": r["q_key"], "db_sha256": sha,
                        "stored_sha256": r["a_text_sha256"]})
    return out


def stratified_sample(rows: list[dict], n: int, seed: int) -> list[dict]:
    """按题干长度分 4 层（四分位）各取约 n/4，短题干层不被稀释。"""
    if n <= 0 or not rows:
        return []
    rows = sorted(rows, key=lambda r: len((r["q_text"] or "").strip()))
    rng = random.Random(seed)
    k = 4
    size = max(1, len(rows) // k)
    chunks = [rows[i * size:(i + 1) * size if i < k - 1 else len(rows)] for i in range(k)]
    per = max(1, n // k)
    picked = []
    for ch in chunks:
        picked += rng.sample(ch, min(per, len(ch)))
    return picked


def run(before: Path, after: Path, *, short_q: int, min_rest: int, trusted: set[str],
        sample: int, seed: int) -> tuple[dict, list[dict]]:
    b_con, a_con = _ro(before), _ro(after)
    try:
        b_rows, a_rows = _load(b_con), _load(a_con)
        overlay_keys: set[str] = set()
        if _has_table(a_con, "answer_overlay"):
            overlay_keys = {r[0] for r in a_con.execute("SELECT q_key FROM answer_overlay")}
        changed = []
        kinds = {"ghost": 0, "prefix": 0, "other": 0}
        for qid, b in b_rows.items():
            a = a_rows.get(qid)
            if a is None:
                continue
            kind = classify_change(b["q_text"], b["a_text"], a["a_text"])
            if kind is None:
                continue
            kinds[kind] += 1
            rec = {"qid": qid, "doc_hash": b["doc_hash"], "kind": kind, "q_text": b["q_text"],
                   "a_before": b["a_text"], "a_after": a["a_text"],
                   "q_key": a.get("q_key", ""), "answer_source": b.get("answer_source", ""),
                   "answer_state_before": b.get("answer_state", ""),
                   "answer_state_after": a.get("answer_state", "")}
            rec["flags"] = (risk_flags(rec, short_q=short_q, min_rest=min_rest, trusted=trusted,
                                       overlay_keys=overlay_keys) if kind == "prefix" else [])
            changed.append(rec)
        qtext_by_key = {a["q_key"]: a["q_text"] for a in a_rows.values() if a.get("q_key")}
        polluted = overlay_polluted(a_con, qtext_by_key)
        sha_bad = overlay_sha_mismatch(a_con)
    finally:
        b_con.close()
        a_con.close()

    prefix = [c for c in changed if c["kind"] == "prefix"]
    risky = [c for c in prefix if c["flags"]]
    clean = [c for c in prefix if not c["flags"]]
    flag_counts: dict[str, int] = {}
    for c in risky:
        for f in c["flags"]:
            flag_counts[f] = flag_counts.get(f, 0) + 1
    picked = stratified_sample(clean, sample, seed)
    for c in picked:
        c["flags"] = ["sample"]
    summary = {
        "changed": len(changed), "kinds": kinds, "prefix_risky": len(risky),
        "prefix_clean": len(clean), "flag_counts": flag_counts,
        "sampled_clean": len(picked), "seed": seed,
        "overlay_polluted": len(polluted), "overlay_polluted_examples": polluted[:5],
        "overlay_sha_mismatch": len(sha_bad), "overlay_sha_mismatch_examples": sha_bad[:5],
        "verdict": ("ATTENTION" if polluted or sha_bad or flag_counts.get("short_rest") or
                    flag_counts.get("short_q") else "OK"),
    }
    return summary, risky + picked


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="repair_answer_stem 落库后只读抽检")
    ap.add_argument("--before", required=True, help="修复前的 pinned 备份库")
    ap.add_argument("--after", required=True, help="当前主库")
    ap.add_argument("--out", default="stem_repair_audit.csv")
    ap.add_argument("--sample", type=int, default=60, help="无风险标记的前缀修复里分层抽样条数")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--short-q", type=int, default=8, help="题干长度 <= 此值记 short_q")
    ap.add_argument("--min-rest", type=int, default=10, help="剥离后答案长度 < 此值记 short_rest")
    ap.add_argument("--trusted-sources", default=DEFAULT_TRUSTED_SOURCES,
                    help="逗号分隔；answer_source 命中则记 trusted_src（默认对齐 docs/72 枚举："
                         "llm,llm_unverified；空串=原文；新增人工来源命名时同步默认）")
    args = ap.parse_args(argv)
    for p in (args.before, args.after):
        if not Path(p).exists():
            print(json.dumps({"error": f"库不存在：{p}"}, ensure_ascii=False), file=sys.stderr)
            return 2
    trusted = {s.strip() for s in args.trusted_sources.split(",") if s.strip()}
    summary, rows = run(Path(args.before), Path(args.after), short_q=args.short_q,
                        min_rest=args.min_rest, trusted=trusted, sample=args.sample,
                        seed=args.seed)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["qid", "doc_hash", "flags", "q_text", "a_before", "a_after",
                    "answer_source", "verdict(ok/误伤)", "note"])
        for r in rows:
            w.writerow([r["qid"], r["doc_hash"], "|".join(r["flags"]), r["q_text"],
                        r["a_before"][:300], r["a_after"][:300], r["answer_source"], "", ""])
    summary["csv"] = str(out)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0 if summary["verdict"] == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
