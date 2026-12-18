# -*- coding: utf-8 -*-
"""存量 a_text 题干污染修复（旧切题器把题干重复进答案）。

只处理两类确定模式（规则与 `refresh.shrink_guard` 共用 `quality_rules.answer_stem_repair`）：
1. `a_text.strip() == q_text.strip()`：幽灵答案（只重复题干）→ 清空答案，按 answer_state 重新归类；
2. `a_text.strip()` 以 `q_text.strip()` + 换行/冒号开头 → 去掉重复题干前缀，保留真实答案正文。
   冒号分隔只在题干像问句或足够长时剥离，避免短关键词题干误删答案首词。

覆盖表联动（2026-12-19 复核 P1）：`extract.apply_answer_overlays` 每次重抽都会按 `q_key`
把 `answer_overlay.a_text` 整段套回 questions。若被修复题的 `q_key` 在覆盖表里：
- 覆盖行同样能按同一规则修成相同正文 → 一并更新 `a_text` 与 `a_text_sha256`；
- 覆盖行与库内不一致且无法同修 → 跳过该题并在 `overlay_conflicts` 里点名，避免下次重抽把污染带回来。

审计留痕：`--apply` 在同一事务里为涉及的文档写 `document_events`（kind=`answer_stem_repair`），
记录 qid 与修复类型；不改 `answer_confirmed_at`（自动修复不能冒充人工确认）。

默认只报告不写库；`--apply` 先热备（pinned 标签）再在事务内更新。幂等。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import nullcontext
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))

from mianjing_kb import answer_state as astate  # noqa: E402
from mianjing_kb import quality_rules as qrules  # noqa: E402
from mianjing_kb.kb import config, db as kbdb, events as kbevents, wlock  # noqa: E402

LOCK_WAIT_SEC = 30
EVENT_KIND = "answer_stem_repair"


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _repair_one(q_text: str, a_text: str) -> tuple[str, str] | None:
    """返回 (kind, new_a_text) 或 None（委托共享规则 quality_rules.answer_stem_repair）。"""
    return qrules.answer_stem_repair(q_text, a_text)


def _overlay_rows(conn: sqlite3.Connection) -> tuple[dict[str, dict], bool] | tuple[None, bool]:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "answer_overlay" not in tables:
        return None, False
    cols = {r[1] for r in conn.execute("PRAGMA table_info(answer_overlay)")}
    has_sha = "a_text_sha256" in cols
    pick = "q_key, COALESCE(a_text,'') AS a_text" + (", COALESCE(a_text_sha256,'') AS a_text_sha256"
                                                       if has_sha else ", '' AS a_text_sha256")
    rows = {r["q_key"]: {"a_text": r["a_text"], "a_text_sha256": r["a_text_sha256"]}
            for r in conn.execute(f"SELECT {pick} FROM answer_overlay")}
    return rows, has_sha


def repair_rows(conn: sqlite3.Connection, apply: bool = False) -> dict:
    conn.row_factory = sqlite3.Row
    qcols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    q_key_expr = "COALESCE(q_key,'') AS q_key" if "q_key" in qcols else "'' AS q_key"
    rows = conn.execute(
        "SELECT qid, doc_hash, q_text, COALESCE(a_text,'') AS a_text, "
        f"COALESCE(answer_state,'') AS answer_state, {q_key_expr} "
        "FROM questions ORDER BY qid"
    ).fetchall()
    overlay, has_sha = _overlay_rows(conn)

    changes: list[tuple[sqlite3.Row, str, str]] = []
    overlay_updates: list[tuple[str, str]] = []
    overlay_conflicts: list[dict] = []
    overlay_hits = 0
    for r in rows:
        hit = _repair_one(r["q_text"], r["a_text"])
        if not hit:
            continue
        kind, new_a = hit
        if new_a == r["a_text"]:
            continue
        qkey = r["q_key"]
        if overlay is not None and qkey and qkey in overlay:
            overlay_hits += 1
            old_overlay = overlay[qkey]["a_text"]
            ohit = _repair_one(r["q_text"], old_overlay)
            if ohit and ohit[1].strip() == new_a.strip():
                overlay_updates.append((qkey, new_a))
            else:
                # 覆盖表内容与库内答案不同源：跳过该题，避免修复后被下次重抽覆盖回去
                overlay_conflicts.append({
                    "qid": r["qid"], "q_key": qkey,
                    "overlay_head": (old_overlay or "")[:80],
                    "question_head": (r["a_text"] or "")[:80],
                })
                continue
        changes.append((r, kind, new_a))

    ghosts = [c for c in changes if c[1] == "ghost"]
    docs = sorted({c[0]["doc_hash"] for c in changes if c[0]["doc_hash"]})
    out: dict = {
        "scanned": len(rows),
        "candidates": len(changes),
        "ghost": len(ghosts),
        "prefix": len(changes) - len(ghosts),
        "docs": len(docs),
        "overlay_hits": overlay_hits,
        "overlay_planned": len(overlay_updates),
        "overlay_updates": 0,
        "overlay_conflicts": len(overlay_conflicts),
        "overlay_conflict_examples": overlay_conflicts[:5],
        "events_written": 0,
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
        if overlay_updates and overlay is not None:
            for qkey, new_a in overlay_updates:
                if has_sha:
                    cur = conn.execute(
                        "UPDATE answer_overlay SET a_text=?, a_text_sha256=? WHERE q_key=?",
                        (new_a, _sha256(new_a), qkey))
                else:
                    cur = conn.execute(
                        "UPDATE answer_overlay SET a_text=? WHERE q_key=?", (new_a, qkey))
                out["overlay_updates"] += cur.rowcount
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
        # 审计留痕：按文档写 document_events，同事务提交
        by_doc: dict[str, list[tuple[int, str]]] = {}
        for r, kind, _new in changes:
            if r["doc_hash"]:
                by_doc.setdefault(r["doc_hash"], []).append((r["qid"], kind))
        for doc_hash, items in sorted(by_doc.items()):
            payload = {
                "qids": sorted(q for q, _k in items),
                "prefix": sum(1 for _q, k in items if k == "prefix"),
                "ghost": sum(1 for _q, k in items if k == "ghost"),
            }
            if kbevents.append(conn, doc_hash, EVENT_KIND, payload):
                out["events_written"] += 1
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
