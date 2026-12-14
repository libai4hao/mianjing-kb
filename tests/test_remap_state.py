# -*- coding: utf-8 -*-
"""remap_state：重抽换血时把治理字段从旧题挂回新题（只补空、不覆盖）。"""
import json
import sqlite3

from mianjing_kb import remap_state as rs

LABELS = ["topic", "qtype", "difficulty", "tags", "position", "quality"]
ANSWERS = ["a_text", "answer_state", "answer_source", "answer_model", "answered_at"]


def _db():
    con = sqlite3.connect(":memory:")
    con.execute(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT,"
        " q_norm_hash TEXT, q_key TEXT, topic TEXT, qtype TEXT, difficulty INTEGER,"
        " tags TEXT, position TEXT, quality TEXT, a_text TEXT, answer_state TEXT,"
        " answer_source TEXT, answer_model TEXT, answered_at TEXT)")
    return con


def _insert(con, qid, doc, text, h, **kw):
    cols = ["qid", "doc_hash", "q_text", "q_norm_hash", "q_key", *kw]
    con.execute(f"INSERT INTO questions({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                [qid, doc, text, h, f"{doc}:{h}", *kw.values()])


def _snap(rows):
    return {"md_rel": {}, "label_cols": LABELS, "answer_cols": ANSWERS,
            "docs": {"d1": rows}}


def test_exact_hash_carries_labels_into_empty_new_row():
    # 真实流程：快照来自换血前的旧行，库里现在是换血后的新行（qid 变了、标签为空）
    con = _db()
    _insert(con, 101, "d1", "Redis 怎么持久化", "h1", qtype="八股")
    old = [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
            "topic": "Redis", "tags": '["RDB"]', "qtype": "八股"}]
    res = rs.apply_snapshot(con, _snap(old), apply=True)
    row = con.execute("SELECT topic,tags FROM questions WHERE qid=101").fetchone()
    assert row == ("Redis", '["RDB"]')
    assert res["rows_updated"] == 1 and res["fields"]["topic"] == 1


def test_containment_matches_longer_new_question():
    con = _db()
    _insert(con, 1, "d1", "什么是 Redis 持久化？说说 RDB 和 AOF 的区别和取舍", "h-new", qtype="八股")
    old = [{"qid": 1, "q_text": "什么是 Redis 持久化", "q_norm_hash": "h-old", "topic": "Redis"}]
    res = rs.apply_snapshot(con, _snap(old), apply=True)
    assert con.execute("SELECT topic FROM questions WHERE qid=1").fetchone()[0] == "Redis"
    assert res["docs"]["d1"]["by_how"] == {"contain": 1}


def test_does_not_overwrite_new_extraction_labels():
    con = _db()
    _insert(con, 1, "d1", "Redis 怎么持久化", "h1", topic="缓存", tags='["AOF"]', qtype="八股")
    old = [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
            "topic": "Redis", "tags": '["RDB"]'}]
    rs.apply_snapshot(con, _snap(old), apply=True)
    assert con.execute("SELECT topic,tags FROM questions WHERE qid=1").fetchone() == ("缓存", '["AOF"]')


def test_answer_carried_only_when_new_is_empty_and_old_has_provenance():
    con = _db()
    _insert(con, 1, "d1", "Redis 怎么持久化", "h1", topic="Redis", qtype="八股", a_text="")
    _insert(con, 2, "d1", "MySQL 索引结构", "h2", topic="MySQL", qtype="八股", a_text="B+树")
    old = [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1", "topic": "Redis",
            "a_text": "RDB 快照 + AOF 日志", "answer_source": "llm", "answered_at": "2026-12-01"},
           {"qid": 2, "q_text": "MySQL 索引结构", "q_norm_hash": "h2", "topic": "MySQL",
            "a_text": "旧答案", "answer_source": "llm"}]
    res = rs.apply_snapshot(con, _snap(old), apply=True)
    assert con.execute("SELECT a_text,answer_source FROM questions WHERE qid=1").fetchone() == \
        ("RDB 快照 + AOF 日志", "llm")
    assert con.execute("SELECT a_text FROM questions WHERE qid=2").fetchone()[0] == "B+树"
    assert res["fields"]["a_text"] == 1


def test_unmatched_governed_rows_are_reported_not_dropped():
    con = _db()
    _insert(con, 1, "d1", "全新题目：Kafka 分区再平衡流程", "h-new", qtype="八股")
    old = [{"qid": 9, "q_text": "老题目：JVM 逃逸分析", "q_norm_hash": "h-old", "topic": "JVM"}]
    res = rs.apply_snapshot(con, _snap(old), apply=False)
    assert res["unmatched_governed"] == 1
    assert res["docs"]["d1"]["unmatched_samples"][0]["qid"] == 9
    assert res["applied"] is False


def test_qtype_default_is_not_treated_as_governed_state():
    """M2：老行的"八股"是抽取默认值，不该被当成已治理数据搬进新行。"""
    con = _db()
    _insert(con, 1, "d1", "Redis 怎么持久化", "h1", qtype="八股")
    old = [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1", "qtype": "八股"}]
    res = rs.apply_snapshot(con, _snap(old), apply=True)
    assert con.execute("SELECT qtype FROM questions WHERE qid=1").fetchone()[0] == "八股"
    assert "qtype" not in res["fields"]
    # 而"八股"也不构成治理证据：同一行被判成未匹配时不该报 unmatched_governed
    assert rs._governed({"qtype": "八股"}) is False
    assert rs._governed({"qtype": "算法"}) is True


def test_qtype_governed_value_overrides_new_default():
    """M2 的另一半：真判过的题型（算法）要能补进新行的默认值，别把 M2 修成"永不搬题型"。"""
    con = _db()
    _insert(con, 1, "d1", "Redis 怎么持久化", "h1", qtype="八股")
    old = [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1", "qtype": "算法"}]
    rs.apply_snapshot(con, _snap(old), apply=True)
    assert con.execute("SELECT qtype FROM questions WHERE qid=1").fetchone()[0] == "算法"


def test_qtype_new_judged_value_wins():
    """新行 chunker 已判出"场景"时不许被旧值顶回去。"""
    con = _db()
    _insert(con, 1, "d1", "Redis 怎么持久化", "h1", qtype="场景")
    old = [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1", "qtype": "算法"}]
    rs.apply_snapshot(con, _snap(old), apply=True)
    assert con.execute("SELECT qtype FROM questions WHERE qid=1").fetchone()[0] == "场景"


def test_greedy_assignment_is_one_to_one():
    con = _db()
    _insert(con, 1, "d1", "Redis 持久化方式 RDB", "h1", qtype="八股")
    old = [{"qid": 1, "q_text": "Redis 持久化方式 RDB", "q_norm_hash": "h1", "topic": "A"},
           {"qid": 2, "q_text": "Redis 持久化方式 RDB 简介", "q_norm_hash": "h0", "topic": "B"}]
    res = rs.apply_snapshot(con, _snap(old), apply=True)
    assert res["docs"]["d1"]["matched"] == 1
    assert res["unmatched_governed"] == 1          # 另一条没被硬塞进同一行


# ---------------- 库内快照（T43 方案 A） ----------------

def _db_with_snapshots():
    """带 `governed_snapshots` 的库：DDL 直接复用迁移 025 的实现，避免测试里抄一份。"""
    from mianjing_kb.kb import db as kbdb

    con = _db()
    kbdb._ensure_governed_snapshots(con)
    return con


def test_capture_stores_only_present_fields_and_is_idempotent():
    """只快照有值字段（空串 / `[]` / None 不是治理数据），同键重复捕获仍是一行。"""
    con = _db_with_snapshots()
    rows = [{"qid": 7, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
             "topic": "Redis", "tags": "[]", "difficulty": None, "a_text": ""}]
    assert rs.capture(con, "d1", rows) == 1
    assert json.loads(con.execute("SELECT fields FROM governed_snapshots").fetchone()[0]) == \
        {"topic": "Redis"}
    assert rs.capture(con, "d1", rows) == 1
    assert con.execute("SELECT COUNT(*) FROM governed_snapshots").fetchone()[0] == 1


def test_recapture_resets_applied_state():
    """又重切一轮：上一轮挂好的快照要清回"未应用"，否则这轮的字段永远挂不回去。"""
    con = _db_with_snapshots()
    _insert(con, 11, "d1", "Redis 怎么持久化", "h-new", qtype="八股")
    rs.capture(con, "d1", [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
                            "topic": "Redis"}])
    assert rs.reattach(con, apply=True)["rows_updated"] == 1
    assert con.execute("SELECT applied_at FROM governed_snapshots").fetchone()[0] is not None

    rs.capture(con, "d1", [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
                            "topic": "Redis", "tags": '["RDB"]'}])
    applied, fields = con.execute(
        "SELECT applied_at, fields FROM governed_snapshots").fetchone()
    assert applied is None
    assert json.loads(fields) == {"topic": "Redis", "tags": '["RDB"]'}


def test_reattach_carries_labels_back_after_retokenize():
    """重切后题干变了（hash 变）→ 快照仍能按相似度挂回，挂完 pending 归零。"""
    con = _db_with_snapshots()
    _insert(con, 11, "d1", "Redis 怎么持久化", "h-new", qtype="八股")
    rs.capture(con, "d1", [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
                            "topic": "Redis", "tags": '["RDB"]'}])
    assert rs.pending(con) == {"available": True, "docs": 1, "rows": 1}
    res = rs.reattach(con, apply=True)
    assert res["matched"] == 1 and res["rows_updated"] == 1
    assert con.execute("SELECT topic,tags FROM questions WHERE qid=11").fetchone() == \
        ("Redis", '["RDB"]')
    assert rs.pending(con)["rows"] == 0


def test_reattach_dry_run_writes_nothing():
    con = _db_with_snapshots()
    _insert(con, 11, "d1", "Redis 怎么持久化", "h-new", qtype="八股")
    rs.capture(con, "d1", [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
                            "topic": "Redis"}])
    res = rs.reattach(con, apply=False)
    assert res["applied"] is False and res["rows_updated"] == 1
    assert con.execute("SELECT topic FROM questions WHERE qid=11").fetchone()[0] is None
    assert rs.pending(con)["rows"] == 1


def test_reattach_keeps_unmatched_snapshot_pending():
    """挂不上就留着：下次再重切还有机会，不能因为"这轮没匹配上"把数据丢掉。"""
    con = _db_with_snapshots()
    _insert(con, 11, "d1", "完全不相干的新题干内容在这里", "h-new", qtype="八股")
    rs.capture(con, "d1", [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
                            "topic": "Redis"}])
    res = rs.reattach(con, apply=True)
    assert res["rows_updated"] == 0
    assert res["unmatched"] == 1
    assert rs.pending(con)["rows"] == 1


def test_reattach_does_not_overwrite_new_labels():
    """只补空不覆盖：新题自己抽出来的标签优先（与文件式快照同判据）。"""
    con = _db_with_snapshots()
    _insert(con, 11, "d1", "Redis 怎么持久化", "h-new", topic="缓存", qtype="八股")
    rs.capture(con, "d1", [{"qid": 1, "q_text": "Redis 怎么持久化", "q_norm_hash": "h1",
                            "topic": "Redis", "tags": '["RDB"]'}])
    rs.reattach(con, apply=True)
    row = con.execute("SELECT topic,tags FROM questions WHERE qid=11").fetchone()
    assert row == ("缓存", '["RDB"]')


def test_pending_and_reattach_report_missing_table():
    """没有 025 的库：明确说"没这个表"，而不是静默当成 0 条（那会让运维误判已挂完）。"""
    con = _db()
    assert rs.has_snapshot_table(con) is False
    assert rs.pending(con) == {"available": False, "docs": 0, "rows": 0}
    assert rs.capture(con, "d1", [{"qid": 1, "q_text": "x", "topic": "Redis"}]) == 0
    assert "error" in rs.reattach(con)
