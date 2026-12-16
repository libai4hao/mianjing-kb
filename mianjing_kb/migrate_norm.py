"""归一器升级时的 q_norm_hash 事务迁移（v1 → v2）。

用途：
- 先 dry-run 生成 old_hash → new_hash 快照，核对受影响题数和标签数；
- `--apply` 在同一事务里更新 questions.q_norm/q_norm_hash/q_key/simhash，
  label_facts.q_norm_hash/q_norm_sample/normalizer_version，以及 answer_overlay 的
  q_key/q_norm_hash（按 qid 的 old_q_key → 新 q_key 重映射；2026-12-16 复核 F4）；
- question_variants / canonical 不在这里改：迁移完成后必须重建 canonical，否则旧
  variant 的 q_key 会悬空。

设计约束：
- `--apply` 先强制 `db.backup_db`（与 retire_questions 同口径），被删题全文写入快照
  dropped_pairs，回滚不再依赖操作者手工备份；
- 新口径可能让同一文档的多条题落到同一个 q_norm_hash；按 extract 同款“答案最长”
  保留一条，其余删除，并在报告里列出。
- label_facts 生产库当前为 0；若未来有标签，多个 old_hash 合并到同一 new_hash 时
  按 merged_at DESC, rowid DESC 保留一条，避免撞唯一索引。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from mianjing_kb.kb import config, db, wlock
from mianjing_kb.question_freq import normalize, simhash

NOW_FMT = "%Y-%m-%dT%H:%M:%S"


def _hash(norm: str) -> str:
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _signed64(v: int) -> int:
    return v - (1 << 64) if v >= (1 << 63) else v


def _qkey(doc_hash: str, q_norm_hash: str) -> str:
    return f"{doc_hash}:{q_norm_hash}"


def _load_questions(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT qid, doc_hash, seq, q_text, a_text, q_norm, q_norm_hash, q_key, simhash "
        "FROM questions ORDER BY qid"
    )
    return [dict(r) for r in rows]


def _plan_questions(rows: list[dict]) -> tuple[list[dict], list[dict], set[int], dict[str, str], int]:
    """返回 (updates, drops, drop_qids, old_hash -> new_hash, mapping_conflicts)。"""
    updates: list[dict] = []
    drops: list[dict] = []
    drop_qids: set[int] = set()
    mapping: dict[str, str] = {}
    mapping_conflicts = 0
    for r in rows:
        norm = normalize(r["q_text"] or "")
        h = _hash(norm)
        old = r["q_norm_hash"] or ""
        if old:
            prev = mapping.setdefault(old, h)
            # R6-42：旧 hash 只存 16 位，截断撞车时一个旧 hash 对多个新 hash——
            # 标签归因按首条，冲突数必须进报告，不能静默。
            if prev != h:
                mapping_conflicts += 1
        updates.append({
            "qid": r["qid"],
            "doc_hash": r["doc_hash"],
            "seq": r["seq"],
            "q_text": r["q_text"],
            "a_text": r["a_text"],
            "q_norm": norm,
            "q_norm_hash": h,
            "q_key": _qkey(r["doc_hash"], h),
            "simhash": _signed64(simhash(norm)),
            "old_q_norm": r["q_norm"],
            "old_q_norm_hash": old,
            "old_q_key": r["q_key"],
            "old_simhash": r["simhash"],
        })

    # 同一文档、同一新 hash 只保留答案最长的一条；长度相同保留 qid 小的。
    by_doc_hash: dict[tuple[str, str], list[dict]] = {}
    for u in updates:
        by_doc_hash.setdefault((u["doc_hash"], u["q_norm_hash"]), []).append(u)
    for group in by_doc_hash.values():
        if len(group) < 2:
            continue
        keep = sorted(group, key=lambda x: (-len(x.get("a_text") or ""), x["qid"]))[0]
        for u in group:
            if u["qid"] != keep["qid"]:
                drops.append(u)
                drop_qids.add(u["qid"])
    return updates, drops, drop_qids, mapping, mapping_conflicts


def _load_labels(conn: sqlite3.Connection) -> list[dict]:
    try:
        rows = conn.execute("SELECT * FROM label_facts ORDER BY rowid").fetchall()
    except sqlite3.OperationalError:
        # 旧库没有 017 字段时，至少保证 dry-run 不因 schema 未迁移而失败。
        rows = conn.execute(
            "SELECT q_norm_hash, topic, qtype, difficulty, tags, merged_at FROM label_facts "
            "ORDER BY rowid"
        ).fetchall()
    return [dict(r) for r in rows]


def _plan_labels(rows: list[dict], mapping: dict[str, str],
                 q_by_old_hash: dict[str, dict]) -> tuple[list[dict], list[dict], int]:
    """重写标签主键。返回 (新标签, 冲突丢弃, 无法映射保留数)。"""
    planned: list[dict] = []
    dropped: list[dict] = []
    unknown = 0
    groups: dict[str, list[dict]] = {}
    for r in rows:
        old = r.get("q_norm_hash") or ""
        new = mapping.get(old)
        sample = r.get("q_norm_sample") or ""
        if new is None and sample:
            new = _hash(normalize(sample))
        if new is None:
            # 没有快照、也没有对应题目：保留原 hash，但不要伪标成新版本。
            unknown += 1
            new = old
        row = dict(r)
        row["old_q_norm_hash"] = old
        row["_new_q_norm_hash"] = new
        q = q_by_old_hash.get(old)
        if q:
            row["q_norm_sample"] = q["q_norm"]
        row["normalizer_version"] = (
            config.NORMALIZER_VERSION if q or sample else row.get("normalizer_version")
        )
        groups.setdefault(new, []).append(row)

    for new, group in groups.items():
        if len(group) > 1:
            keep = sorted(
                group,
                key=lambda x: (str(x.get("merged_at") or ""), int(x.get("rowid") or 0)),
                reverse=True,
            )[0]
            dropped.extend(x for x in group if x is not keep)
            planned.append(keep)
        else:
            planned.append(group[0])
    return planned, dropped, unknown


def _load_overlay(conn: sqlite3.Connection) -> list[dict]:
    """读 answer_overlay（迁移 032）。旧库无此表时返回空列表。"""
    has = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='answer_overlay'").fetchone()
    if not has:
        return []
    rows = conn.execute("SELECT q_key, q_norm_hash FROM answer_overlay ORDER BY q_key").fetchall()
    return [dict(r) for r in rows]


def _plan_overlay(rows: list[dict], updates: list[dict], drop_qids: set[int]) -> dict:
    """answer_overlay 的 q_key 随归一器重算迁移（2026-12-16 复核 F4）。

    overlay 只存 `q_key`（old doc_hash:old_hash），归一器升版后必失配且不报错——
    按 `old_q_key → 新 q_key`（同一 qid 的 updates 项已带两者）重映射；被合并删掉
    的重复行与保留行的新 q_key 相同，保留行的 overlay 优先占位，重复行记冲突不覆盖。
    """
    by_old = {u["old_q_key"]: u for u in updates if u.get("old_q_key")}
    existing = {r["q_key"] for r in rows}
    unmapped = [r["q_key"] for r in rows if r["q_key"] not in by_old]
    candidates = []
    for r in rows:
        u = by_old.get(r["q_key"])
        if u is None:
            continue
        if u["q_key"] == r["q_key"] and u["q_norm_hash"] == r["q_norm_hash"]:
            continue
        candidates.append((r, u))
    # 保留行（不在 drop_qids）先占位，被删重复行后到，冲突只记不覆盖
    candidates.sort(key=lambda ru: (1 if ru[1]["qid"] in drop_qids else 0, ru[0]["q_key"]))
    moved_old = {r["q_key"] for r, _ in candidates}
    occupied = existing - moved_old
    remap, collisions = [], []
    for r, u in candidates:
        target = u["q_key"]
        if target in occupied:
            collisions.append({"old_q_key": r["q_key"], "new_q_key": target,
                               "reason": "target_occupied"})
            continue
        occupied.add(target)
        remap.append({"old_q_key": r["q_key"], "new_q_key": target,
                      "new_q_norm_hash": u["q_norm_hash"], "qid": u["qid"]})
    return {"total": len(rows), "remap": remap, "collisions": collisions,
            "unmapped": unmapped}


def _apply(conn: sqlite3.Connection, plan: dict) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for u in plan["updates"]:
            if u["qid"] in plan["drop_qids"]:
                continue
            # 先把 key 挪到临时命名空间，避免新旧 q_key 在唯一索引上互相撞。
            conn.execute(
                "UPDATE questions SET q_key=? WHERE qid=?",
                (f"__qnorm_mig__:{u['qid']}", u["qid"]),
            )
        if plan["drop_qids"]:
            conn.executemany(
                "DELETE FROM questions WHERE qid=?",
                [(qid,) for qid in sorted(plan["drop_qids"])],
            )
        for u in plan["updates"]:
            if u["qid"] in plan["drop_qids"]:
                continue
            conn.execute(
                "UPDATE questions SET q_norm=?, q_norm_hash=?, q_key=?, simhash=? WHERE qid=?",
                (u["q_norm"], u["q_norm_hash"], u["q_key"], u["simhash"], u["qid"]),
            )

        # 标签表：重写主键，同时保留原有 topic/qtype/difficulty/tags/置信度字段。
        # 列清单按库里的实际列动态取（017 加过 normalizer_version/q_norm_sample，
        # 024 加过 orphaned_at）：硬编码列会把后加的列静默写成 NULL——024 的 orphaned_at
        # 是"孤儿事实何时失效"的唯一溯源，整表重写一次就全丢了，且不报错、不进报告。
        conn.execute("DELETE FROM label_facts")
        table_cols = [r[1] for r in conn.execute("PRAGMA table_info(label_facts)").fetchall()]
        for r in plan["labels"]:
            cols = [c for c in table_cols if c in r]
            if "q_norm_hash" not in cols:
                raise RuntimeError("label_facts 缺少 q_norm_hash 列，无法迁移")
            vals = []
            for c in cols:
                if c == "q_norm_hash":
                    vals.append(r.get("_new_q_norm_hash") or r.get("q_norm_hash"))
                elif c == "source":
                    vals.append(r.get("source") or "model")
                else:
                    vals.append(r.get(c))
            # 列名来自 PRAGMA table_info（库自身 schema），不是外部输入。
            conn.execute(
                f"INSERT INTO label_facts ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})",
                vals,
            )
        # answer_overlay 的 q_key 同步重映射（2026-12-16 复核 F4）：先挪到临时命名空间
        # 再落新 key，避免新旧 q_key 在 PK 上互撞。计划为空时（旧库无表）不动。
        remap = plan.get("overlay_remap") or []
        if remap:
            for m in remap:
                conn.execute("UPDATE answer_overlay SET q_key=? WHERE q_key=?",
                             (f"__qnorm_mig_overlay__:{m['old_q_key']}", m["old_q_key"]))
            for m in remap:
                conn.execute(
                    "UPDATE answer_overlay SET q_key=?, q_norm_hash=? WHERE q_key=?",
                    (m["new_q_key"], m["new_q_norm_hash"],
                     f"__qnorm_mig_overlay__:{m['old_q_key']}"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def run(db_path: Path, *, apply: bool = False, out: Path | None = None) -> dict:
    db_path = Path(db_path)
    if apply:
        lock = wlock.write_lock(
            "kb",
            tool="migrate_norm",
            build_dir=db_path.parent,
            target=db_path,
        )
    else:
        from contextlib import nullcontext
        lock = nullcontext(None)

    with lock:
        backup = db.backup_db(db_path) if apply else None   # R6-20：与 retire_questions 同口径强制备份
        conn = db.connect(db_path, readonly=not apply)
        try:
            questions = _load_questions(conn)
            updates, drops, drop_qids, mapping, mapping_conflicts = _plan_questions(questions)
            # 供 label_facts 回填 q_norm_sample：old hash 对应一条代表题。
            q_by_old_hash: dict[str, dict] = {}
            for u in updates:
                q_by_old_hash.setdefault(u["old_q_norm_hash"], u)
            label_rows = _load_labels(conn)
            labels, label_drops, label_unknown = _plan_labels(
                label_rows, mapping, q_by_old_hash,
            )
            labels_total = len(label_rows)
            overlay = _plan_overlay(_load_overlay(conn), updates, drop_qids)
            changed = sum(
                1 for u in updates
                if u["old_q_norm"] != u["q_norm"]
                or u["old_q_norm_hash"] != u["q_norm_hash"]
                or u["old_q_key"] != u["q_key"]
                or u["old_simhash"] != u["simhash"]
            )
            plan = {
                "db": str(db_path),
                "generated_at": datetime.now().strftime(NOW_FMT),
                "normalizer_version": config.NORMALIZER_VERSION,
                "dry_run": not apply,
                "questions_total": len(questions),
                "questions_changed": changed,
                "questions_dropped": len(drops),
                "drop_qids": sorted(drop_qids),
                "dropped_pairs": [
                    # R6-20：被删行全文入快照，单靠快照即可 INSERT 复原
                    {"qid": d["qid"], "doc_hash": d["doc_hash"], "new_hash": d["q_norm_hash"],
                     "q_text": d.get("q_text"), "a_text": d.get("a_text"),
                     "old_q_norm": d.get("old_q_norm"),
                     "old_q_norm_hash": d.get("old_q_norm_hash"),
                     "old_q_key": d.get("old_q_key"), "old_simhash": d.get("old_simhash")}
                    for d in drops
                ],
                "labels_total": labels_total,
                "labels_rewritten": len(labels),
                "labels_dropped": len(label_drops),
                "labels_unmapped": label_unknown,
                "overlay_total": overlay["total"],
                "overlay_remap": overlay["remap"],
                "overlay_collisions": overlay["collisions"],
                "overlay_unmapped": overlay["unmapped"],
                "old_to_new": dict(sorted(mapping.items())),
                "updates": updates,
                "labels": labels,
                "drop_qids_set": drop_qids,
            }
            if apply:
                _apply(conn, plan)
            summary = {
                k: plan[k] for k in (
                    "db", "generated_at", "normalizer_version", "dry_run",
                    "questions_total", "questions_changed", "questions_dropped",
                    "labels_total", "labels_rewritten", "labels_dropped",
                    "labels_unmapped",
                )
            }
            summary["old_to_new_count"] = len(plan["old_to_new"])
            summary["hash_mapping_conflicts"] = mapping_conflicts
            summary["overlay_total"] = plan["overlay_total"]
            summary["overlay_remapped"] = len(plan["overlay_remap"])
            summary["overlay_collisions"] = plan["overlay_collisions"]
            summary["overlay_unmapped"] = plan["overlay_unmapped"]
            if backup is not None:
                summary["backup"] = str(backup)
            summary["drop_qids"] = plan["drop_qids"]
            summary["dropped_pairs"] = plan["dropped_pairs"]
            summary["requires_canonical_rebuild"] = True
            if out is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                snapshot = dict(summary)
                # 迁移快照必须能复核每个旧 hash 的新去向；只存计数无法在回滚/审计时使用。
                snapshot["old_to_new"] = plan["old_to_new"]
                out.write_text(
                    json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            return summary
        finally:
            conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="q_norm_hash 归一器迁移（dry-run 默认）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只出快照）")
    ap.add_argument("--out", default="", help="快照 JSON 路径；默认 <db 目录>/qnorm_migration.json")
    args = ap.parse_args(argv)
    db_path = Path(args.db)
    out = Path(args.out) if args.out else db_path.parent / "qnorm_migration.json"
    result = run(db_path, apply=args.apply, out=out)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
