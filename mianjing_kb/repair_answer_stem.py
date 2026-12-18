# -*- coding: utf-8 -*-
"""存量 a_text 题干污染修复（旧切题器把题干重复进答案）。

只处理两类确定模式：
1. `a_text.strip() == q_text.strip()`：幽灵答案（只重复题干）→ 清空答案，按 answer_state 重新归类；
2. `a_text.strip()` 以 `q_text.strip()` + 换行/冒号开头 → 去掉重复题干前缀，保留真实答案正文。

默认只报告不写库；`--apply` 先热备（pinned 标签）再在事务内更新。幂等。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import nullcontext
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))

from mianjing_kb import answer_state as astate  # noqa: E402
from mianjing_kb.kb import config, db as kbdb, wlock  # noqa: E402

LOCK_WAIT_SEC = 30


def _repair_one(q_text: str, a_text: str) -> tuple[str, str] | None:
    """返回 (kind, new_a_text) 或 None。"""
    q = (q_text or "").strip()
    a = (a_text or "").strip()
    if not q or not a:
        return None
    if a == q:
        return "ghost", ""
    if a.startswith(q) and a[len(q):len(q) + 1] in "\n\r:：":
        rest = a[len(q):].lstrip(" \t\r\n:：")
        if rest.strip():
            return "prefix", rest
        return "ghost", ""
    return None


def repair_rows(conn: sqlite3.Connection, apply: bool = False) -> dict:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT qid, doc_hash, q_text, COALESCE(a_text,'') AS a_text, "
        "COALESCE(answer_state,'') AS answer_state "
        "FROM questions ORDER BY qid"
    ).fetchall()
    changes: list[tuple[sqlite3.Row, str, str]] = []
    for r in rows:
        hit = _repair_one(r["q_text"], r["a_text"])
        if hit:
            kind, new_a = hit
            if new_a != r["a_text"]:
                changes.append((r, kind, new_a))
    ghosts = [c for c in changes if c[1] == "ghost"]
    docs = sorted({c[0]["doc_hash"] for c in changes if c[0]["doc_hash"]})
    out: dict = {
        "scanned": len(rows),
        "candidates": len(changes),
        "ghost": len(ghosts),
        "prefix": len(changes) - len(ghosts),
        "docs": len(docs),
        "applied": bool(apply),
        "updated": 0,
        "state_changes": 0,
        "examples": [
            {"qid": r["qid"], "kind": kind,
             "before": (r["a_text"] or "")[:120], "after": new_a[:120]}
            for r, kind, new_a in changes[:5]
        ],
    }
    if not apply:
        return out
    with conn:
        for r, _kind, new_a in changes:
            out["updated"] += conn.execute(
                "UPDATE questions SET a_text=? WHERE qid=?", (new_a, r["qid"])
            ).rowcount
        # 只有被清空答案的题需要重新归类；人工 rejected 状态保持不变
        cleared = {r["qid"] for r, kind, _new in changes if kind == "ghost"}
        if cleared:
            classified = astate.classify(conn)["state"]
            for qid in sorted(cleared):
                st = classified.get(qid)
                if not st:
                    continue
                out["state_changes"] += conn.execute(
                    "UPDATE questions SET answer_state=? WHERE qid=? "
                    "AND COALESCE(answer_state,'')<>? AND COALESCE(answer_state,'')<>?",
                    (st, qid, st, astate.REJECTED),
                ).rowcount
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="修复存量 a_text 的题干重复污染")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--apply", action="store_true", help="真正写库（先热备）；默认只报告")
    args = ap.parse_args(argv)
    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"库不存在：{path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    lock = nullcontext()
    if args.apply:
        lock = wlock.write_lock(wlock.lock_name_for_target(path), tool="repair_answer_stem",
                                build_dir=path.parent, wait_sec=LOCK_WAIT_SEC, target=path)
    try:
        with lock:
            conn = kbdb.connect(path, create=False, readonly=not args.apply)
            try:
                if args.apply:
                    backup = kbdb.backup_db(path, label="pre-answer-stem-repair")
                    out = repair_rows(conn, True)
                    out["backup"] = str(backup)
                else:
                    out = repair_rows(conn, False)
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
