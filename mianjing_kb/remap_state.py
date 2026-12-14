# -*- coding: utf-8 -*-
"""remap_state：重抽换血时把旧题治理字段重挂到新题上。

背景（docs/65）：`extract` 的状态保护会拦下「重抽后旧题对不上」的文档，因为替换会丢掉
补答溯源、标签与最后一份标签事实。实测这 43 篇里 165/168 条旧题**正文仍逐字留在 md 里**，
只是新切块粒度更细、没再单独切出来——题没消失，只是题干变了形态（被并入更大的块），
所以不能盲目 `--allow-state-loss`，也不该一直不替换。

本模块走两段式，穿插在 extract 前后：

    1. snapshot（只读）：把目标文档现有题的治理字段存成 JSON
    2. extract --doc-list ... --allow-state-loss（真正替换题行）
    3. apply：按「精确 hash > 包含关系 > 文本相似度」把快照里的治理字段挂回新题

挂载策略是**只补空不覆盖**：新题自己抽出来的标签/答案优先；旧值只在对应字段为空时补上。
带补答溯源的旧答案（answer_source 非空）视为人工/LLM 产物，若新题答案为空则整组搬回。

口径：匹配只在同一 `doc_hash` 内做，1:1 贪心分配，宁可不挂也不错挂；挂不上的一律列出来。

用法：
    python -m mianjing_kb.remap_state --db <kb.sqlite> --doc-list <list.txt> --snapshot <out.json>
    python -m mianjing_kb.remap_state --db <kb.sqlite> --snapshot <out.json> --apply
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from mianjing_kb import chunker  # noqa: E402  # M2：默认题型哨兵与 extract 同源
from mianjing_kb.kb import config  # noqa: E402
from mianjing_kb.kb import db as kbdb, wlock  # noqa: E402

LABEL_COLS = ("topic", "qtype", "difficulty", "tags", "position", "quality", "canonical_q")
ANSWER_COLS = ("a_text", "answer_state", "answer_source", "answer_model", "answered_at")
NOW_FMT = "%Y-%m-%dT%H:%M:%S"
DEFAULT_MIN_RATIO = 0.86
MIN_CONTAIN_RATIO = 0.25         # 包含关系里短串至少占长串四分之一
MIN_CONTAIN_CHARS = 8            # 短串太短（“什么是”这种）不算包含命中
_WS = re.compile(r"\s+")


def _norm(s) -> str:
    return _WS.sub("", str(s or "")).lower()


def _present(value) -> bool:
    """治理字段非空判定：None/空串/`[]` 都算空。"""
    if value is None:
        return False
    return str(value).strip() not in ("", "[]")


def _tracked_columns(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
    columns = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    return ([c for c in LABEL_COLS if c in columns],
            [c for c in ANSWER_COLS if c in columns])


def snapshot(conn: sqlite3.Connection, doc_hashes: list[str],
             md_root: Path | None = None) -> dict:
    """只读：把目标文档现有题连同治理字段整批导出。"""
    label_cols, answer_cols = _tracked_columns(conn)
    cols = ["qid", "q_text", "q_norm_hash", *label_cols, *answer_cols]
    docs: dict[str, list[dict]] = {}
    for dh in doc_hashes:
        rows = [dict(zip(cols, r)) for r in conn.execute(
            f"SELECT {','.join(cols)} FROM questions WHERE doc_hash=? ORDER BY qid", (dh,))]
        docs[dh] = rows
    md_rel: dict[str, str] = {}
    if md_root is not None:
        from mianjing_kb.kb import mdmap
        mapping = mdmap.build(conn, Path(md_root))
        for prod in mapping.products:
            if prod.get("doc_hash") in docs:
                md_rel[prod["doc_hash"]] = prod["rel"]
    return {"created_at": datetime.now().strftime(NOW_FMT), "md_rel": md_rel,
            "label_cols": label_cols, "answer_cols": answer_cols, "docs": docs}


def _candidates(old: dict, new_rows: list[dict], min_ratio: float) -> list[tuple[float, int, str]]:
    """返回 (score, new_index, how)；按 score 降序。"""
    out: list[tuple[float, int, str]] = []
    old_hash = str(old.get("q_norm_hash") or "")
    old_norm = _norm(old.get("q_text"))
    if not old_norm:
        return out
    for idx, row in enumerate(new_rows):
        new_hash = str(row.get("q_norm_hash") or "")
        if old_hash and old_hash == new_hash:
            out.append((1.0, idx, "hash"))
            continue
        new_norm = _norm(row.get("q_text"))
        if not new_norm:
            continue
        short, long_ = (old_norm, new_norm) if len(old_norm) <= len(new_norm) else (new_norm, old_norm)
        if short and short in long_ and len(short) >= MIN_CONTAIN_CHARS \
                and len(short) / len(long_) >= MIN_CONTAIN_RATIO:
            out.append((0.95, idx, "contain"))
            continue
        ratio = difflib.SequenceMatcher(None, old_norm, new_norm).ratio()
        if ratio >= min_ratio:
            out.append((ratio, idx, "ratio"))
    out.sort(key=lambda x: (-x[0], x[1]))
    return out


def match_rows(old_rows: list[dict], new_rows: list[dict], min_ratio: float = DEFAULT_MIN_RATIO) -> list[dict]:
    """1:1 贪心匹配：先按全部候选对按分数排序，再逐个认领，已被占用的跳过。"""
    pairs: list[tuple[float, int, int, str]] = []
    for oi, old in enumerate(old_rows):
        for score, ni, how in _candidates(old, new_rows, min_ratio):
            pairs.append((score, oi, ni, how))
    pairs.sort(key=lambda x: (-x[0], x[1], x[2]))
    used_old: set[int] = set()
    used_new: set[int] = set()
    matched: list[dict] = []
    for score, oi, ni, how in pairs:
        if oi in used_old or ni in used_new:
            continue
        used_old.add(oi)
        used_new.add(ni)
        matched.append({"old_index": oi, "new_index": ni, "score": round(score, 4), "how": how})
    return matched


def plan_doc(old_rows: list[dict], new_rows: list[dict], min_ratio: float = DEFAULT_MIN_RATIO) -> dict:
    matched = match_rows(old_rows, new_rows, min_ratio)
    matched_old = {m["old_index"] for m in matched}
    unmatched = [old_rows[i] for i in range(len(old_rows)) if i not in matched_old]
    governed = [r for r in unmatched if _governed(r)]
    by_how: dict[str, int] = {}
    for m in matched:
        by_how[m["how"]] = by_how.get(m["how"], 0) + 1
    return {"old": len(old_rows), "new": len(new_rows), "matched": len(matched),
            "by_how": by_how, "unmatched_governed": len(governed),
            "unmatched_total": len(unmatched), "matched_pairs": matched,
            "unmatched_samples": [{"qid": r.get("qid"), "q_text": str(r.get("q_text"))[:70]}
                                  for r in governed[:5]]}


def _governed(row: dict) -> bool:
    if _present(row.get("answer_source")) or _present(row.get("answer_model")):
        return True
    if any(_present(row.get(c)) for c in LABEL_COLS if c != "qtype"):
        return True
    return str(row.get("qtype") or "") not in ("", chunker.QTYPE_DEFAULT)


def _merge_into(new: dict, old: dict, label_cols: list[str], answer_cols: list[str]) -> dict:
    """只补空不覆盖；返回 {字段: 值} 的更新集。"""
    updates: dict[str, object] = {}
    for col in label_cols:
        if col == "qtype":
            # M2：默认题型（八股）不是治理证据，不能拿来填；但真判过的题型仍要搬进
            # 新行"没判出来"（空/仍是默认值）的位置。
            old_qtype = str(old.get(col) or "")
            new_qtype = str(new.get(col) or "")
            if new_qtype in ("", chunker.QTYPE_DEFAULT) \
                    and old_qtype not in ("", chunker.QTYPE_DEFAULT):
                updates[col] = old.get(col)
            continue
        if not _present(new.get(col)) and _present(old.get(col)):
            updates[col] = old.get(col)
    # 答案：新答案为空才搬旧答案，且只在旧答案带溯源（人工/LLM 产物）时搬
    if "a_text" in answer_cols and not _present(new.get("a_text")) and _present(old.get("a_text")) \
            and (_present(old.get("answer_source")) or _present(old.get("answer_model"))):
        for col in answer_cols:
            if _present(old.get(col)):
                updates[col] = old.get(col)
    return updates


def apply_snapshot(conn: sqlite3.Connection, snap: dict, *, apply: bool = False,
                   min_ratio: float = DEFAULT_MIN_RATIO) -> dict:
    label_cols = snap.get("label_cols") or list(LABEL_COLS)
    answer_cols = snap.get("answer_cols") or list(ANSWER_COLS)
    _, live_answer_cols = _tracked_columns(conn)
    answer_cols = [c for c in answer_cols if c in live_answer_cols] or answer_cols
    result: dict = {"docs": {}, "rows_updated": 0, "fields": {}, "unmatched_governed": 0,
                    "applied": False}
    pending: list[tuple[int, dict]] = []
    for dh, old_rows in snap["docs"].items():
        cur_rows = [dict(zip(["qid", "q_text", "q_norm_hash", *label_cols, *answer_cols], r))
                    for r in conn.execute(
                        f"SELECT qid,q_text,q_norm_hash,{','.join([*label_cols, *answer_cols])} "
                        "FROM questions WHERE doc_hash=? ORDER BY qid", (dh,))]
        info = plan_doc(old_rows, cur_rows, min_ratio)
        for pair in info.pop("matched_pairs"):
            old = old_rows[pair["old_index"]]
            new = cur_rows[pair["new_index"]]
            updates = _merge_into(new, old, label_cols, answer_cols)
            if updates:
                pending.append((int(new["qid"]), updates))
        result["docs"][dh] = info
        result["unmatched_governed"] += info["unmatched_governed"]
    result["rows_updated"] = len(pending)
    for _qid, updates in pending:
        for col in updates:
            result["fields"][col] = result["fields"].get(col, 0) + 1
    if apply and pending:
        for qid, updates in pending:
            cols = list(updates)
            conn.execute(
                f"UPDATE questions SET {','.join(f'{c}=?' for c in cols)} WHERE qid=?",
                [*[updates[c] for c in cols], qid])
        result["applied"] = True
    return result


def preview_chunks(snap: dict, md_root: Path, min_ratio: float = DEFAULT_MIN_RATIO) -> dict:
    """替换前预演：用生产同一条链路把 md 重切一遍，看快照里的旧题能挂回多少。

    只读，不碰库；用来在 `extract --allow-state-loss` 之前确认阈值是否合适。
    """
    from mianjing_kb.extract import _rows_from_text

    result: dict = {"docs": {}, "matched": 0, "old": 0, "new": 0,
                    "unmatched_governed": 0, "by_how": {}, "missed": []}
    for dh, old_rows in snap["docs"].items():
        rel = (snap.get("md_rel") or {}).get(dh)
        if not rel:
            result["docs"][dh] = {"error": "md_rel 缺失"}
            continue
        md_path = md_root / rel
        if not md_path.exists():
            result["docs"][dh] = {"error": "md 不存在"}
            continue
        new_rows = _rows_from_text(dh, md_path.read_text(encoding="utf-8", errors="replace"))
        info = plan_doc(old_rows, new_rows, min_ratio)
        result["docs"][dh] = {k: v for k, v in info.items() if k != "matched_pairs"}
        for pair in info["matched_pairs"]:
            if pair["how"] != "hash":
                result["missed"].append({"doc": rel, "how": pair["how"], "score": pair["score"],
                                         "old": str(old_rows[pair["old_index"]].get("q_text"))[:50]})
        result["matched"] += info["matched"]
        result["old"] += info["old"]
        result["new"] += info["new"]
        result["unmatched_governed"] += info["unmatched_governed"]
        for how, n in info["by_how"].items():
            result["by_how"][how] = result["by_how"].get(how, 0) + n
    result["missed"] = result["missed"][:20]
    return result


def _read_doc_list(path: Path) -> list[str]:
    return [l.strip() for l in path.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.startswith("#")]


# ---------------- 库内快照（T43 方案 A） ----------------
# 文件式快照要求人手工"先 snapshot、再 extract、再 apply"，中间任何一步漏掉就会丢治理字段。
# 库内快照把这一步交给程序：extract 替换前自动 capture，替换后由 reattach 重挂，
# 于是"保护"从"永久拦截"变成"可重算的延迟重挂"。

SNAPSHOT_TABLE = "governed_snapshots"
SNAPSHOT_FIELDS = LABEL_COLS + ANSWER_COLS


def has_snapshot_table(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (SNAPSHOT_TABLE,)
    ).fetchone() is not None


def _snapshot_fields(row: dict) -> dict:
    """只快照**有值**的治理字段：空值存进去毫无意义，还会让"只补空不覆盖"误判成有治理数据。"""
    return {c: row[c] for c in SNAPSHOT_FIELDS if c in row and _present(row.get(c))}


def capture(conn: sqlite3.Connection, doc_hash: str, rows: list[dict], *,
            now: str | None = None) -> int:
    """把一批旧题的治理字段写进库内快照（幂等）。返回写入行数。

    同一 `(doc_hash, q_norm_hash, q_text)` 重复捕获时刷新字段并**清回未应用**：又重切了一轮，
    上一轮的挂载结果已经失效，要按新题再挂一次。表不存在（旧库未迁到 025）时返回 0，
    调用方据此维持原 fail-closed。
    """
    if not has_snapshot_table(conn):
        return 0
    ts = now or datetime.now().strftime(NOW_FMT)
    n = 0
    for row in rows:
        fields = _snapshot_fields(row)
        if not fields:
            continue
        conn.execute(
            "INSERT INTO governed_snapshots (doc_hash,q_norm_hash,qid,q_text,fields,captured_at) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(doc_hash,q_norm_hash,q_text) DO UPDATE SET "
            " fields=excluded.fields, captured_at=excluded.captured_at, qid=excluded.qid, "
            " applied_at=NULL, applied_qid=NULL, applied_how=NULL, applied_score=NULL",
            (doc_hash, str(row.get("q_norm_hash") or ""), row.get("qid"),
             str(row.get("q_text") or ""), json.dumps(fields, ensure_ascii=False), ts))
        n += 1
    return n


def pending(conn: sqlite3.Connection, doc_hashes: list[str] | None = None) -> dict:
    """待重挂的快照行统计（供 status / 运维一眼看到"还有多少治理字段没挂回去"）。"""
    if not has_snapshot_table(conn):
        return {"available": False, "docs": 0, "rows": 0}
    where, params = "applied_at IS NULL", []
    if doc_hashes:
        where += f" AND doc_hash IN ({','.join('?' * len(doc_hashes))})"
        params = list(doc_hashes)
    row = conn.execute(
        f"SELECT COUNT(DISTINCT doc_hash), COUNT(*) FROM governed_snapshots WHERE {where}",
        params).fetchone()
    return {"available": True, "docs": row[0] or 0, "rows": row[1] or 0}


def reattach(conn: sqlite3.Connection, *, doc_hashes: list[str] | None = None,
             apply: bool = False, min_ratio: float = DEFAULT_MIN_RATIO) -> dict:
    """把库内快照里的治理字段挂回当前题（与文件式 `apply_snapshot` 同判据）。

    「精确 hash > 包含关系 > 文本相似度」1:1 贪心匹配，只补空不覆盖；匹配上的快照行标
    `applied_at`，没匹配上的**保持未应用**（下次重切后还有机会挂上），并在结果里计数。
    """
    result: dict = {"docs": {}, "matched": 0, "rows_updated": 0, "fields": {},
                    "unmatched": 0, "applied": False}
    if not has_snapshot_table(conn):
        result["error"] = "本库没有 governed_snapshots（先应用迁移 025）"
        return result
    where, params = "applied_at IS NULL", []
    if doc_hashes:
        where += f" AND doc_hash IN ({','.join('?' * len(doc_hashes))})"
        params = list(doc_hashes)
    rows = conn.execute(
        f"SELECT id,doc_hash,q_norm_hash,qid,q_text,fields FROM governed_snapshots "
        f"WHERE {where} ORDER BY doc_hash, id", params).fetchall()
    if not rows:
        return result
    label_cols, answer_cols = _tracked_columns(conn)
    by_doc: dict[str, list] = {}
    for r in rows:                     # 不依赖 row_factory：CLI 与测试连接都可能是 tuple
        by_doc.setdefault(r[1], []).append(r)
    ts = datetime.now().strftime(NOW_FMT)
    updates: list[tuple[int, dict]] = []          # (新题 qid, 字段更新)
    marks: list[tuple[str, int, int, str, float]] = []   # (applied_at, 快照id, 新qid, how, score)
    for dh, snaps in by_doc.items():
        old_rows = []
        for s in snaps:                # 列序：id, doc_hash, q_norm_hash, qid, q_text, fields
            extra = json.loads(s[5] or "{}")
            old_rows.append({"qid": s[3], "q_text": s[4], "q_norm_hash": s[2], **extra})
        cur_rows = [dict(zip(["qid", "q_text", "q_norm_hash", *label_cols, *answer_cols], r))
                    for r in conn.execute(
                        f"SELECT qid,q_text,q_norm_hash,{','.join([*label_cols, *answer_cols])} "
                        "FROM questions WHERE doc_hash=? ORDER BY qid", (dh,))]
        info = plan_doc(old_rows, cur_rows, min_ratio)
        pairs = info.pop("matched_pairs")
        for pair in pairs:
            old = old_rows[pair["old_index"]]
            new = cur_rows[pair["new_index"]]
            delta = _merge_into(new, old, label_cols, answer_cols)
            if delta:
                updates.append((int(new["qid"]), delta))
            marks.append((ts, snaps[pair["old_index"]][0], int(new["qid"]),
                          pair["how"], float(pair["score"])))
        result["docs"][dh] = {k: v for k, v in info.items() if k != "unmatched_samples"}
        result["unmatched"] += info["unmatched_governed"]
    result["matched"] = len(marks)
    result["rows_updated"] = len(updates)
    for _qid, delta in updates:
        for col in delta:
            result["fields"][col] = result["fields"].get(col, 0) + 1
    if apply:
        for qid, delta in updates:
            cols = list(delta)
            conn.execute(
                f"UPDATE questions SET {','.join(f'{c}=?' for c in cols)} WHERE qid=?",
                [*[delta[c] for c in cols], qid])
        for at, sid, qid, how, score in marks:
            conn.execute(
                "UPDATE governed_snapshots SET applied_at=?, applied_qid=?, applied_how=?, "
                "applied_score=? WHERE id=?", (at, qid, how, score, sid))
        result["applied"] = True
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="治理字段重挂：文件快照 / 库内快照 / 重挂")
    ap.add_argument("--db", required=True, help="目标库（kb.sqlite）")
    ap.add_argument("--doc-hash", action="append", default=[], help="目标 doc_hash，可给多次")
    ap.add_argument("--doc-list", help="每行一个 doc_hash 的清单")
    ap.add_argument("--snapshot", help="快照文件：无 --apply 时写入，有 --apply 时读取")
    ap.add_argument("--min-ratio", type=float, default=DEFAULT_MIN_RATIO, help="文本相似度阈值")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只出计划）")
    ap.add_argument("--md-root", help="20-题库MD 根目录；给了就顺带记 md_rel 供预演用")
    ap.add_argument("--preview", action="store_true",
                    help="预演：按生产链路重切 md，只看快照旧题能挂回多少（只读）")
    ap.add_argument("--reattach", action="store_true",
                    help="把库内快照（governed_snapshots）里的治理字段挂回当前题（默认只出计划）")
    ap.add_argument("--pending", action="store_true", help="只打印库内待重挂的快照行数")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"数据库不存在：{path}"}, ensure_ascii=False))
        return 2
    if args.pending:
        conn = sqlite3.connect(kbdb.ro_uri(path), uri=True)
        conn.row_factory = sqlite3.Row
        try:
            res = pending(conn, list(args.doc_hash) or None)
        finally:
            conn.close()
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res.get("available", True) else 2
    if args.reattach:
        hashes = list(args.doc_hash)
        if args.doc_list:
            hashes += _read_doc_list(Path(args.doc_list))
        try:
            with wlock.write_lock(wlock.lock_name_for_target(path), tool="remap_state",
                                  build_dir=path.parent, wait_sec=30.0, target=path):
                backup = kbdb.backup_db(path) if args.apply else None
                conn = sqlite3.connect(str(path))
                conn.row_factory = sqlite3.Row
                try:
                    with conn:
                        res = reattach(conn, doc_hashes=hashes or None,
                                       apply=args.apply, min_ratio=args.min_ratio)
                    if backup:
                        res["backup"] = str(backup)
                finally:
                    conn.close()
        except wlock.LockHeld as ex:
            print(json.dumps({"verdict": "ABORT", "why": str(ex)}, ensure_ascii=False, indent=1))
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if "error" not in res else 2

    snap_path = Path(args.snapshot) if args.snapshot else None
    if snap_path is None:
        ap.error("需要 --snapshot（文件快照）或 --reattach / --pending（库内快照）")

    if args.preview:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        if not snap.get("md_rel"):
            print(json.dumps({"error": "快照里没有 md_rel；重新跑一次 snapshot 时带 --md-root"},
                             ensure_ascii=False))
            return 2
        md_root = Path(args.md_root) if args.md_root else config.QUESTION_MD_DIR
        print(json.dumps(preview_chunks(snap, md_root, args.min_ratio), ensure_ascii=False, indent=1))
        return 0

    if args.apply:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        try:
            with wlock.write_lock(wlock.lock_name_for_target(path), tool="remap_state",
                                  build_dir=path.parent, wait_sec=30.0, target=path):
                backup = kbdb.backup_db(path)
                conn = sqlite3.connect(str(path))
                conn.row_factory = sqlite3.Row
                try:
                    with conn:
                        res = apply_snapshot(conn, snap, apply=True, min_ratio=args.min_ratio)
                    res["backup"] = str(backup)
                finally:
                    conn.close()
        except wlock.LockHeld as ex:
            print(json.dumps({"verdict": "ABORT", "why": str(ex)}, ensure_ascii=False, indent=1))
            return 2
        for info in res["docs"].values():
            info.pop("matched_pairs", None)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0

    hashes = list(args.doc_hash)
    if args.doc_list:
        hashes += _read_doc_list(Path(args.doc_list))
    if not hashes:
        ap.error("需要 --doc-hash 或 --doc-list")
    conn = sqlite3.connect(kbdb.ro_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        snap = snapshot(conn, list(dict.fromkeys(hashes)),
                        Path(args.md_root) if args.md_root else config.QUESTION_MD_DIR)
    finally:
        conn.close()
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    total = sum(len(v) for v in snap["docs"].values())
    print(json.dumps({"snapshot": str(snap_path), "docs": len(snap["docs"]), "rows": total},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
