# -*- coding: utf-8 -*-
"""P2-③ review_cli：灰区件人工复核入口。

灰区桶：
  review    dispatch 判 review 的件（需人工裁定）
  suggest   dispatch 判 supersede_suggest 的件（建议退役，待确认）
  quarantined 隔离区件（source_documents.status='quarantined'）
  lowconf   conf='low' 的低信度题（只读展示，不改）

用法：
    python -m mianjing_kb.review_cli                       # 全灰区汇总
    python -m mianjing_kb.review_cli --list suggest        # 看某桶明细
    python -m mianjing_kb.review_cli --resolve <rel或file_name> --status superseded --note "退役：V1.1 已替换"
        # 默认只预览（命中件 + 旧/新状态 + note），加 --apply 才落库
        # 只允许 classified/superseded/rejected 三态；note 自动带时间戳留痕
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb.kb import config, db, events, status, wlock  # noqa: E402

RESOLVABLE = {status.CLASSIFIED, status.SUPERSEDED, status.REJECTED}


def _plan_rows() -> list[dict]:
    plan = Path(config.BUILD_DIR) / "dispatch_plan.csv"
    if not plan.exists():
        return []
    return list(csv.DictReader(plan.open(encoding="utf-8-sig")))


def gray(conn) -> dict:
    plan = _plan_rows()
    buckets = {
        "review": [r for r in plan if r["route"] == "review"],
        "suggest": [r for r in plan if r["route"] == "supersede_suggest"],
        "quarantined": [dict(r) for r in conn.execute(
            "SELECT doc_hash, file_name, dir_path, note FROM source_documents "
            f"WHERE status='{status.QUARANTINED}'").fetchall()],
    }
    lowconf = conn.execute(
        "SELECT COUNT(*) FROM questions WHERE conf='low'").fetchone()[0]
    return {k: {"count": len(v), "rows": v} for k, v in buckets.items()} | {
        "lowconf": {"count": lowconf, "rows": [
            dict(r) for r in conn.execute(
                "SELECT qid, doc_hash, q_text, qtype FROM questions WHERE conf='low' LIMIT 10").fetchall()]}}


def _like_any(key: str) -> str:
    """关键字 → LIKE 模式：% _ \\ 按字面转义（文件名里的 '_' 很常见，不能当通配符）。"""
    k = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{k}%"


def resolve(conn, key: str, status: str, note: str, *, apply: bool = True) -> dict:
    """把匹配件改成 status 并追加 note。

    `apply=False`（CLI 默认）只回预览：命中哪一件、旧/新状态、将要追加的 note，
    不写库、不记事件——改状态会直接影响 G5/复核队列，手滑一次就是"文件凭空退役"。
    """
    if status not in RESOLVABLE:
        return {"ok": False, "err": f"status 只允许 {sorted(RESOLVABLE)}"}
    pat = _like_any(key)
    rows = conn.execute(
        "SELECT doc_hash, file_name, status, note FROM source_documents "
        "WHERE src_path LIKE ? ESCAPE '\\' OR file_name LIKE ? ESCAPE '\\'",
        (pat, pat)).fetchall()
    if not rows:
        return {"ok": False, "err": f"未找到匹配件: {key}"}
    if len(rows) > 1:
        exact = [r for r in rows if r["file_name"] == key]
        if len(exact) == 1:
            rows = exact            # 全名精确命中优先，避免同名前缀件挡路
    if len(rows) > 1:
        return {"ok": False, "err": f"匹配到 {len(rows)} 件，请用更精确关键字",
                "candidates": [r["file_name"] for r in rows]}
    row = rows[0]
    stamp = datetime.now().strftime("%Y-%m-%d")
    entry = f"[review_cli {stamp}] {status}: {note}".rstrip()
    old_note = (row["note"] or "").strip()
    # 追加而非覆盖：converted_to / replaced_by / needs_convert 等留痕要留给 G5 与人工
    new_note = f"{old_note} | {entry}" if old_note else entry
    if not apply:
        return {"ok": True, "dry_run": True, "file_name": row["file_name"],
                "old_status": row["status"], "new_status": status,
                "note_preview": new_note,
                "hint": "预览未落库——确认无误后同命令加 --apply"}
    conn.execute("UPDATE source_documents SET status=?, note=? WHERE doc_hash=?",
                 (status, new_note, row["doc_hash"]))
    # note 与事件双写（T12）：人工复核也进事件表，读方不必再解析 "[review_cli ...]" 文本
    events.append(conn, row["doc_hash"], events.KIND_REVIEW,
                  {"status": status, "note": note, "at": stamp})
    conn.commit()
    return {"ok": True, "file_name": row["file_name"],
            "old_status": row["status"], "new_status": status, "note": new_note}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="灰区复核")
    ap.add_argument("--list", choices=["review", "suggest", "quarantined", "lowconf"])
    ap.add_argument("--resolve", default=None, help="rel 尾段或 file_name 关键字")
    ap.add_argument("--status", default=None, choices=sorted(RESOLVABLE))
    ap.add_argument("--note", default="")
    ap.add_argument("--apply", action="store_true",
                    help="真正落库（默认只预览命中件与新旧状态）")
    args = ap.parse_args(argv)

    # R6-12：--list 是只读巡检，不能借 db.connect 的 PRAGMA 把 DELETE 库永久切成 WAL
    can_write = bool(args.resolve and args.apply)
    conn = db.connect(config.DB_PATH, create=False, readonly=not can_write)
    try:
        if args.resolve:
            if not args.status:
                print(json.dumps({"ok": False, "err": "--resolve 需配合 --status"},
                                 ensure_ascii=False))
                return 2
            if not args.apply:
                # 预览不持写锁、不写库：只读连接上跑同一套匹配逻辑
                out = resolve(conn, args.resolve, args.status, args.note, apply=False)
                print(json.dumps(out, ensure_ascii=False, indent=1))
                return 0 if out["ok"] else 2
            try:
                with wlock.write_lock("kb", tool="review_cli",
                                      build_dir=Path(config.DB_PATH).parent, target=config.DB_PATH):
                    out = resolve(conn, args.resolve, args.status, args.note)
            except wlock.LockHeld as ex:
                print(json.dumps({"ok": False, "err": str(ex)}, ensure_ascii=False, indent=1),
                      file=sys.stderr)
                return 2
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0 if out["ok"] else 2
        g = gray(conn)
    finally:
        conn.close()
    if args.list:
        print(json.dumps({args.list: g[args.list]}, ensure_ascii=False, indent=1))
    else:
        print(json.dumps({k: v["count"] for k, v in g.items()}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
