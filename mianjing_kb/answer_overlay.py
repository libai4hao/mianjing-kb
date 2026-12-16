# -*- coding: utf-8 -*-
"""answer_overlay：人工择优合并答案的覆盖表（稳定键 `q_key`），重抽后自动套回。

背景（2026-12-16 外部复核 P0-1）：P12 Tier B 退役时把 13 条更完整的答案人工择优合并
进了保留方的 `questions.a_text`（clean 7 / rest2 4 / rest3 2，见 build/ops 各批
`answer_merge_plan_*.csv` 的 `manual_upgrade` 行），而 `extract.store` 的重抽规则是
"新源答案非空则以源文为准"——保留方一旦重抽，就会退回截断版且没有任何拦截。

本表（迁移 032）以稳定身份 `q_key`（`doc_hash:q_norm_hash`，跨重抽不变）存最终答案正文：
- `import-plan`：从各批 answer_merge_plan CSV 的 `manual_upgrade` 行导入，逐条校验
  库内当前 `a_text` 的 SHA256 == 计划 `new_sha256`（防止把错行/过期计划导进去）；
- `extract.store` 在插完新题、重挂 `label_facts` 之后调 `apply_answer_overlays`，
  按 `q_key` 把覆盖表里的 `a_text` 覆写回去并置 `answer_state='ok'`（`rejected` 的题跳过）。

用法：
    python -m mianjing_kb.answer_overlay --db <kb.sqlite> --batch p12-tierb-clean \
        --plan <answer_merge_plan_xxx.csv>            # 预览（只读，`kb answer-overlay` 同）
    python -m mianjing_kb.answer_overlay --db <kb.sqlite> --list   # 列出覆盖行/题状态/孤儿（只读）
    ... --apply                                        # 写库（写锁 + 写前备份 + 迁移）
    ... --apply --allow-partial                        # 计划与库不一致时仍导已验证条目（默认 ABORT）
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from contextlib import nullcontext

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.kb import config, db, wlock  # noqa: E402

UPGRADE_KIND = "manual_upgrade"
COLUMNS = ("q_key", "q_norm_hash", "a_text", "a_text_sha256", "batch", "note", "created_at")


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def load_plan_rows(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return [r for r in csv.DictReader(fh) if (r.get("change_kind") or "") == UPGRADE_KIND]


def collect_entries(conn, plan_path: Path, batch: str, *, now: str | None = None) -> dict:
    """把一份合并计划里的 manual_upgrade 行校验成 answer_overlay 条目。只读。"""
    created_at = now or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    entries, missing, mismatch = [], [], []
    plan_rows = load_plan_rows(plan_path)
    for r in plan_rows:
        keeper_qid = int(r["keeper_qid"])
        row = conn.execute(
            "SELECT qid, q_key, q_norm_hash, a_text FROM questions WHERE qid=?",
            (keeper_qid,)).fetchone()
        if row is None:
            missing.append(keeper_qid)
            continue
        a_text = row["a_text"] or ""
        if sha256_text(a_text) != r["new_sha256"] or row["q_norm_hash"] != r["q_norm_hash"]:
            mismatch.append({"keeper_qid": keeper_qid, "q_key": row["q_key"],
                             "db_sha256": sha256_text(a_text),
                             "plan_new_sha256": r["new_sha256"]})
            continue
        entries.append({
            "q_key": row["q_key"], "q_norm_hash": row["q_norm_hash"],
            "a_text": a_text, "a_text_sha256": r["new_sha256"],
            "batch": batch, "note": (r.get("note") or "").strip() or None,
            "created_at": created_at,
        })
    return {"entries": entries, "missing": missing, "mismatch": mismatch,
            "plan_rows": len(plan_rows)}


def upsert(conn, entries: list[dict]) -> int:
    n = 0
    for e in entries:
        conn.execute(
            "INSERT OR REPLACE INTO answer_overlay "
            "(q_key, q_norm_hash, a_text, a_text_sha256, batch, note, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (e["q_key"], e["q_norm_hash"], e["a_text"], e["a_text_sha256"],
             e["batch"], e["note"], e["created_at"]))
        n += 1
    return n


def count_overlay(conn) -> int:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "answer_overlay" not in tables:
        return 0
    return conn.execute("SELECT COUNT(*) FROM answer_overlay").fetchone()[0]


def orphan_keys(conn) -> list[str]:
    """覆盖表里找不到同 `q_key` 题目的键（如 q_key 被重写/题目退役后未同步）。只读。"""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "answer_overlay" not in tables:
        return []
    rows = conn.execute(
        "SELECT ao.q_key FROM answer_overlay ao LEFT JOIN questions q ON q.q_key=ao.q_key "
        "WHERE q.qid IS NULL ORDER BY ao.q_key").fetchall()
    return [r[0] for r in rows]


def list_entries(conn) -> list[dict]:
    """列出覆盖表条目并对照 questions 现状（qid 为空 = 孤儿；current_synced 看库内是否已套回）。"""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "answer_overlay" not in tables:
        return []
    rows = conn.execute(
        "SELECT ao.q_key, ao.q_norm_hash, ao.batch, ao.note, ao.created_at, ao.a_text, "
        "ao.a_text_sha256, q.qid AS qid, q.a_text AS db_a_text, q.answer_state AS answer_state "
        "FROM answer_overlay ao LEFT JOIN questions q ON q.q_key=ao.q_key "
        "ORDER BY ao.created_at, ao.q_key").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["orphan"] = d["qid"] is None
        d["current_synced"] = (d["db_a_text"] == d["a_text"])
        d["sha_ok"] = (sha256_text(d["a_text"]) == d["a_text_sha256"])
        out.append(d)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="人工择优答案覆盖表（answer_overlay）导入与预览")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--batch", help="批次标识，如 p12-tierb-clean（--list 时不需要）")
    ap.add_argument("--plan", action="append", default=[],
                    help="answer_merge_plan CSV 路径，可给多次（--list 时不需要）")
    ap.add_argument("--list", action="store_true",
                    help="列出覆盖表条目、对应题状态与孤儿键（只读）")
    ap.add_argument("--apply", action="store_true", help="写库（默认只预览）")
    ap.add_argument("--allow-partial", action="store_true",
                    help="计划里存在 missing/mismatch 时仍写入已验证条目（默认整体中止，不写库）")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"数据库不存在：{path}"}, ensure_ascii=False))
        return 2
    if not args.list and (not args.batch or not args.plan):
        print(json.dumps({"error": "需要 --batch 与至少一个 --plan（或使用 --list）"},
                         ensure_ascii=False))
        return 2
    apply = bool(args.apply) and not args.list
    lock = nullcontext()
    if apply:
        lock = wlock.write_lock("kb", tool="answer_overlay", build_dir=path.parent,
                                wait_sec=30.0, target=path)
    try:
        with lock:
            conn = db.connect(path, create=False, readonly=not apply)
            try:
                if args.list:
                    entries = list_entries(conn)
                    print(json.dumps({
                        "overlay_total": len(entries),
                        "orphans": [e["q_key"] for e in entries if e["orphan"]],
                        "entries": entries,
                    }, ensure_ascii=False, indent=1))
                    return 0
                out = {"batch": args.batch, "apply": apply, "plans": [],
                       "overlay_total": count_overlay(conn),
                       "overlay_orphans": len(orphan_keys(conn))}
                entries: list[dict] = []
                blocked = False
                for plan in args.plan:
                    res = collect_entries(conn, Path(plan), args.batch)
                    if res["missing"] or res["mismatch"]:
                        blocked = True
                    out["plans"].append({
                        "plan": str(plan), "plan_rows": res["plan_rows"],
                        "upgrades": len(res["entries"]) + len(res["mismatch"]) + len(res["missing"]),
                        "verified": len(res["entries"]),
                        "missing": res["missing"], "mismatch": res["mismatch"],
                    })
                    entries.extend(res["entries"])
                out["verified"] = len(entries)
                if apply and blocked and not args.allow_partial:
                    out["verdict"] = "ABORT"
                    out["why"] = ("计划与库内现状不一致（missing/mismatch），未写库；"
                                  "确认只导已验证条目请重跑并加 --allow-partial")
                    print(json.dumps(out, ensure_ascii=False, indent=1))
                    return 2
                if apply:
                    # 先备份再迁移：备份必须能回到写库前的 schema 与数据（旧序备份的是已迁移库）
                    backup = db.backup_db(path)
                    db.migrate(conn)
                    with conn:
                        out["written"] = upsert(conn, entries)
                        from mianjing_kb.extract import apply_answer_overlays
                        out["questions_updated"] = apply_answer_overlays(conn)
                    out["backup"] = str(backup)
                    out["overlay_total"] = count_overlay(conn)
                print(json.dumps(out, ensure_ascii=False, indent=1))
            finally:
                conn.close()
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex)}, ensure_ascii=False))
        return 2
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
