# -*- coding: utf-8 -*-
"""refresh 发布缩量保护（2026-12-16 复核 P1）：新旧检索库题干/答案/行数对比 + 主库差异对账。"""
import sqlite3

from mianjing_kb import refresh as rf


def _rel_db(path, rows):
    """rows: [(q_key, a_text)] → 面经库结构的最小 questions 表。"""
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY AUTOINCREMENT, q_key TEXT, "
        "doc_hash TEXT, q_norm_hash TEXT, a_text TEXT);")
    for i, (k, a) in enumerate(rows, 1):
        con.execute("INSERT INTO questions(q_key, doc_hash, q_norm_hash, a_text) VALUES (?,?,?,?)",
                    (k, k.split(":")[0], k.split(":")[1] if ":" in k else "", a))
    con.commit()
    con.close()


def _kb_db(path, rows):
    """rows: [(q_key, answer_state, doc_hash, doc_status)]。"""
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE source_documents(doc_hash TEXT PRIMARY KEY, status TEXT);"
        "CREATE TABLE questions(q_key TEXT, doc_hash TEXT, q_norm_hash TEXT, "
        "a_text TEXT, answer_state TEXT);")
    docs = sorted({r[2] for r in rows})
    con.executemany("INSERT OR IGNORE INTO source_documents VALUES (?,?)",
                    [(d, "classified") for d in docs])
    seen = set()
    for k, st, dh, dstatus in rows:
        if dstatus and (dh not in seen):
            con.execute("UPDATE source_documents SET status=? WHERE doc_hash=?", (dstatus, dh))
            seen.add(dh)
        con.execute("INSERT INTO questions(q_key, doc_hash, q_norm_hash, a_text, answer_state) "
                    "VALUES (?,?,?,?,?)", (k, dh, k.split(":")[1] if ":" in k else "", "答", st))
    con.commit()
    con.close()


def _rows(n, prefix="d1", ans="完整答案内容足够长"):
    return [(f"{prefix}:{i:04x}", ans) for i in range(n)]


def test_shrink_guard_passes_when_stable(tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    rows = _rows(60)
    _rel_db(old, rows)
    _rel_db(new, rows)
    kb = tmp_path / "kb.sqlite"
    _kb_db(kb, [(k, "ok", k.split(":")[0], "classified") for k, _ in rows])
    res = rf.shrink_guard(old, new, kb)
    assert res["ok"] is True and res["fails"] == []
    assert res["reconcile"]["kb_minus_shadow"]["total"] == 0


def test_shrink_guard_fails_on_question_drop_and_reconciles(tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    rows = _rows(100)
    _rel_db(old, rows)
    kept, dropped = rows[:90], rows[90:]
    _rel_db(new, kept)
    kb = tmp_path / "kb.sqlite"
    # 被丢的 10 题在主库里源自 superseded 文档 → 对账应归到 doc=superseded
    kb_rows = [(k, "ok", k.split(":")[0], "classified") for k, _ in kept]
    kb_rows += [(k, "ok", "old" + k.split(":")[0], "superseded") for k, _ in dropped]
    _kb_db(kb, kb_rows)
    res = rf.shrink_guard(old, new, kb)
    assert res["ok"] is False
    assert any("题目数缩水" in f for f in res["fails"])
    rec = res["reconcile"]
    assert rec["removed_from_online"]["total"] == 10
    assert rec["removed_from_online"]["by_reason"] == {"doc=superseded": 10}


def test_shrink_guard_fails_on_answer_shrink(tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    rows = _rows(100)
    _rel_db(old, rows)
    new_rows = [(k, ("短" if i < 10 else a)) for i, (k, a) in enumerate(rows)]
    _rel_db(new, new_rows)
    kb = tmp_path / "kb.sqlite"
    _kb_db(kb, [(k, "ok", k.split(":")[0], "classified") for k, _ in rows])
    res = rf.shrink_guard(old, new, kb)
    assert res["ok"] is False
    assert any("答案明显变短" in f for f in res["fails"])
    assert len(res["reconcile"]["samples"]["answer_shrunk"]) == 10


def test_shrink_guard_ignores_answer_stem_repair(tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    q = "接口是否可继承的？"
    rows = [(f"d1:{i:04x}", q + "\n真实答案内容足够长") for i in range(100)]
    rows[0] = (rows[0][0], q)                # 幽灵答案：旧答案只有重复题干
    _rel_db(old, rows)
    new_rows = [(k, "真实答案内容足够长") for k, _a in rows]
    new_rows[0] = (new_rows[0][0], "")      # 幽灵答案被清空
    _rel_db(new, new_rows)
    kb = tmp_path / "kb.sqlite"
    con = sqlite3.connect(kb)
    con.executescript(
        "CREATE TABLE source_documents(doc_hash TEXT PRIMARY KEY, status TEXT);"
        "CREATE TABLE questions(q_key TEXT, doc_hash TEXT, q_norm_hash TEXT, "
        "a_text TEXT, q_text TEXT, answer_state TEXT);")
    con.execute("INSERT INTO source_documents VALUES ('d1','classified')")
    con.executemany(
        "INSERT INTO questions VALUES (?,?,?,?,?,?)",
        [(k, "d1", k.split(":")[1], "真实答案内容足够长", q, "ok") for k, _a in rows])
    con.commit()
    con.close()
    res = rf.shrink_guard(old, new, kb)
    assert res["ok"] is True and res["fails"] == []
    assert "answer_repaired=100" in res["details"]


def test_shrink_guard_reconciles_kb_minus_shadow_without_drop(tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    rows = _rows(60)
    _rel_db(old, rows)
    _rel_db(new, rows)
    kb = tmp_path / "kb.sqlite"
    extra = [(f"sup{i}:aa", "ok", f"sup{i}", "superseded") for i in range(5)]
    _kb_db(kb, [(k, "ok", k.split(":")[0], "classified") for k, _ in rows] + extra)
    res = rf.shrink_guard(old, new, kb)
    assert res["ok"] is True
    assert res["reconcile"]["kb_minus_shadow"] == {
        "total": 5, "by_reason": {"doc=superseded": 5}}


def test_shrink_guard_small_sample_does_not_fail(tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    rows = _rows(5)
    _rel_db(old, rows)
    _rel_db(new, rows[:4])
    kb = tmp_path / "kb.sqlite"
    _kb_db(kb, [(k, "ok", k.split(":")[0], "classified") for k, _ in rows])
    res = rf.shrink_guard(old, new, kb)
    assert res["ok"] is True      # 低于 SHRINK_MIN_SAMPLE，只报不判
    assert res["reconcile"]["removed_from_online"]["total"] == 1


def test_shrink_guard_fails_on_non_repair_answer_lost(tmp_path):
    """评审 P3：答案直接变空（非题干修复）单独设更严上限，样本足够时 1 条即 FAIL。"""
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    rows = _rows(100)
    _rel_db(old, rows)
    new_rows = list(rows)
    new_rows[0] = (new_rows[0][0], "")       # 非题干修复，答案变空
    _rel_db(new, new_rows)
    kb = tmp_path / "kb.sqlite"
    _kb_db(kb, [(k, "ok", k.split(":")[0], "classified") for k, _ in rows])
    res = rf.shrink_guard(old, new, kb)
    assert res["ok"] is False
    assert any("答案变空" in f for f in res["fails"])
