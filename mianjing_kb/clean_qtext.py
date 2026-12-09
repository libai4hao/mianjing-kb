# -*- coding: utf-8 -*-
"""存量题库的题干显示清洗（F4）：只改 q_text，不动 q_norm / q_key。

为什么单独做一个命令，而不是“重跑 extract”：
`extract` 会按当前 chunker 全量重切，切题规则一旦迭代（11-22 的 TOC/续行/列表修复），
题数与 `q_norm_hash` 都会变，牵连标签、向量、canonical。生产 1455 份文档抽样重切，
25 篇里 16 篇题量变化（`1_Java面试宝典` 97→588），那是独立的数据迁移，不是“洗个星号”。
本命令只做显示层清洗：`q_text = clean_question_text(q_text)`，`q_norm`/`q_key` 原样，
所以标签、向量、簇都不需要重算；跑完刷新检索库（build_db 会重建 FTS）即可生效。

用法：
    python -m mianjing_kb.clean_qtext --db build/kb.sqlite            # 只报告（默认 dry-run）
    python -m mianjing_kb.clean_qtext --db build/kb.sqlite --apply    # 真正写库
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import nullcontext
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.kb import config, db as kbdb, wlock  # noqa: E402
from mianjing_kb.kb.qtext import clean_question_text  # noqa: E402

LOCK_WAIT_SEC = 30.0


def clean_rows(conn, apply: bool, samples: int = 10,
               allow_invariant_break: bool = False) -> dict:
    """清洗 q_text；默认只写"清洗后 q_norm 仍可复现"的行。

    2026-12-10 评审 M5：`docs/32` §5 的不变式是"库内 `q_norm` 必须能由 `q_text` 复现"。
    旧实现只改 `q_text` 不动 `q_norm/q_norm_hash/q_key`——对题号还在 `q_norm` 里的
    存量行（迁移前口径），清洗后 `normalize(q_text) != q_norm`，`qsalvage._identity` 与
    `migrate_norm` 按 `q_text` 重算的 hash 会与库内分叉（身份漂移/重复）。
    这类行默认**拒绝写入**并列出；确需清洗就走 `migrate_norm`（同事务重算身份 + 强制备份
    + 快照），或显式 `--allow-invariant-break` 接受分叉。
    """
    from mianjing_kb.question_freq import normalize   # 局部导入：避免顶层拉起 question_freq
    cols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    # 老库/测试库可能没有 q_norm 列：按"身份不按内容"处理（unverified），不因此崩。
    sql = ("SELECT qid, q_text, q_norm FROM questions" if "q_norm" in cols
           else "SELECT qid, q_text, NULL AS q_norm FROM questions")
    scanned = changed = updated = blocked = unverified = 0
    examples: list[dict] = []
    blocked_examples: list[dict] = []
    updates: list[tuple[str, int]] = []
    for row in conn.execute(sql):
        scanned += 1
        old = row["q_text"] or ""
        new = clean_question_text(old)
        if new == old.strip():
            continue
        changed += 1
        stored = new[:2000]                     # 落库值就是截断后的文本，护栏按落库值算
        q_norm = row["q_norm"] or ""
        if q_norm and normalize(stored) != q_norm and not allow_invariant_break:
            blocked += 1
            if len(blocked_examples) < samples:
                blocked_examples.append({"qid": row["qid"], "after": stored[:90],
                                         "q_norm": q_norm[:90],
                                         "normalize_after": normalize(stored)[:90]})
            continue
        if not q_norm:
            unverified += 1                     # q_norm 空 = 身份不按内容，无需护栏
        if len(examples) < samples:
            examples.append({"qid": row["qid"], "before": old[:90], "after": stored[:90]})
        updates.append((stored, row["qid"]))
    if apply and updates:
        conn.executemany("UPDATE questions SET q_text=? WHERE qid=?", updates)
        updated = len(updates)
    return {"scanned": scanned, "changed": changed, "applied": bool(apply),
            "updated": updated, "invariant_blocked": blocked,
            "invariant_unverified": unverified,
            "invariant_break_allowed": bool(allow_invariant_break),
            "blocked_examples": blocked_examples,
            "examples": examples}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="存量题库 q_text 显示清洗（F1 身份不动）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--apply", action="store_true", help="真正写库；默认只报告")
    ap.add_argument("--allow-invariant-break", action="store_true",
                    help="接受清洗后 q_norm 不可复现（身份与 q_text 分叉）；"
                         "默认拒绝这类行并列出——正确做法是走 migrate_norm")
    args = ap.parse_args(argv)
    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"库不存在：{path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    lock = nullcontext()
    if args.apply:
        lock = wlock.write_lock(wlock.lock_name_for_target(path), tool="clean_qtext",
                                build_dir=path.parent, wait_sec=LOCK_WAIT_SEC, target=path)
    try:
        with lock:
            conn = kbdb.connect(path, create=False, readonly=not args.apply)
            conn.row_factory = sqlite3.Row
            try:
                if args.apply:
                    backup = kbdb.backup_db(path)
                    with conn:
                        out = clean_rows(conn, True,
                                         allow_invariant_break=args.allow_invariant_break)
                    out["backup"] = str(backup)
                else:
                    out = clean_rows(conn, False,
                                     allow_invariant_break=args.allow_invariant_break)
            finally:
                conn.close()
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
