# -*- coding: utf-8 -*-
"""2026-12-16 复核 #7/#14：#7 record_status 软退役与驳回上限；#14 canonical_dependents 视图。"""

from mianjing_kb import answer_backfill as ab
from mianjing_kb import canonical as cn
from mianjing_kb import retire_questions as rq
from mianjing_kb.kb import db


def _seed_questions(conn, rows):
    """rows: (doc_hash, seq, q_norm, answer_state)。"""
    for i, (h, seq, norm, st) in enumerate(rows, 1):
        conn.execute(
            "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
            "q_norm_hash, simhash, span_start, span_end, extracted_at, answer_state) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (i, h, seq, norm, "", "八股", "high", norm, norm[:16], 0, 0, 1, "now", st))
    conn.commit()


def _seed_docs(conn, docs):
    for h, topic, status in docs:
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
            "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, topic, collection) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (h, h + "0" * 48, f"{h}.pdf", ".pdf", 1, f"x/{h}.pdf", "02", status,
             "t", "now", "now", topic, f"c-{topic}-{h}"))


def test_migration_034_backfills_record_status_and_view(tmp_path):
    path = tmp_path / "kb.sqlite"
    conn = db.connect(path)
    _seed_docs(conn, [
        ("d1", "JVM", "classified"),
        ("d2", "JVM", "classified"),
        ("d3", "Redis", "classified"),
        ("d4", "JVM", "superseded"),
    ])
    _seed_questions(conn, [
        ("d1", 1, "什么是jvm", "ok"),
        ("d2", 1, "什么是jvm", "ok"),
        ("d1", 2, "垃圾回收", "toc_noise"),
        ("d2", 2, "什么是jvm", "rejected"),
        ("d3", 1, "持久化", "ok"),
        ("d4", 1, "什么是jvm", "ok"),
    ])
    # 回退版本记录重跑 034，验证存量回填
    conn.execute("DELETE FROM schema_version WHERE version='034_record_status_and_dependents_view'")
    conn.commit()
    db.migrate(conn)
    st = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT doc_hash, seq, record_status FROM questions")}
    assert st[("d1", 1)] == "active" and st[("d2", 1)] == "active"
    assert st[("d1", 2)] == "excluded" and st[("d2", 2)] == "excluded"
    assert st[("d3", 1)] == "active" and st[("d4", 1)] == "retired"
    # canonical_dependents 为视图，列与 question_variants 一致
    kind = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='canonical_dependents'").fetchone()[0]
    view_cols = [r[1] for r in conn.execute("PRAGMA table_info(canonical_dependents)")]
    assert kind == "view"
    assert view_cols == ["canonical_id", "q_key", "doc_hash", "collection"]
    # question_freq 只统计 active，toc_noise/rejected/retired 不计
    freq = conn.execute("SELECT q_norm_hash, n_docs FROM question_freq").fetchall()
    assert len(freq) == 1 and freq[0][1] == 2
    # 旧表数据已由视图从 variants 派生
    conn.close()


def test_canonical_excludes_excluded_and_retired(tmp_path):
    from mianjing_kb.kb import config
    path = tmp_path / "kb.sqlite"
    conn = db.connect(path)
    _seed_docs(conn, [("d1", "JVM", "classified"), ("d2", "JVM", "classified"),
                      ("d3", "Redis", "classified")])
    _seed_questions(conn, [
        ("d1", 1, "什么是jvm", "ok"),
        ("d2", 1, "什么是jvm", "ok"),
        ("d1", 2, "目录噪声题", "toc_noise"),
        ("d2", 2, "被驳回的题", "rejected"),
        ("d3", 1, "持久化", "ok"),
    ])
    conn.execute("UPDATE questions SET record_status='excluded' WHERE answer_state IN ('rejected','toc_noise')")
    conn.execute("UPDATE questions SET record_status='retired' WHERE doc_hash='d3'")
    conn.execute("UPDATE questions SET q_key = doc_hash || ':' || CAST(seq AS TEXT)")
    conn.commit()
    orig = config.DB_PATH
    config.DB_PATH = path
    try:
        assert cn.main([]) == 0
    finally:
        config.DB_PATH = orig
    assert conn.execute("SELECT COUNT(*) FROM canonical_questions").fetchone()[0] == 1
    # 只有 d1/d2 两道有效题进入 variants
    assert conn.execute("SELECT COUNT(*) FROM question_variants").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM canonical_dependents").fetchone()[0] == 2
    conn.close()


def test_retire_is_soft_when_record_status_exists(tmp_path):
    path = tmp_path / "kb.sqlite"
    conn = db.connect(path)
    _seed_docs(conn, [("d1", "JVM", "classified"), ("d2", "Redis", "classified")])
    _seed_questions(conn, [("d1", 1, "jvm题", "ok"), ("d2", 1, "redis题", "ok")])
    conn.execute("UPDATE questions SET q_key = doc_hash || ':' || CAST(seq AS TEXT)")
    conn.commit()
    res = rq.retire(conn, ["d1"], apply=True)
    assert res["applied"] is True and res["soft_retired"] == 1
    # 题行保留，只是 record_status='retired'
    rows = dict(conn.execute("SELECT doc_hash, record_status FROM questions").fetchall())
    assert rows == {"d1": "retired", "d2": "active"}
    conn.close()


def test_reject_marks_record_excluded_and_has_mass_cap(tmp_path):
    path = tmp_path / "kb.sqlite"
    conn = db.connect(path)
    _seed_docs(conn, [("d1", "JVM", "classified")])
    _seed_questions(conn, [("d1", i, f"题{i}", "") for i in range(1, 31)])
    conn.commit()
    assert ab.reject_cap(conn) == 20
    items = {r[0]: "noise" for r in conn.execute(
        "SELECT qid FROM questions ORDER BY qid LIMIT 21").fetchall()}
    # CLI 路径：超限默认 ABORT，不写库
    assert ab.main(["--db", str(path), "--reject",
                    "\n".join(f"{qid},noise" for qid in items)]) == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM questions WHERE answer_state='rejected'").fetchone()[0] == 0
    # 单条 reject() 同步 record_status='excluded'
    ab.reject(conn, {1: "noise"})
    st = conn.execute("SELECT answer_state, record_status FROM questions WHERE qid=1").fetchone()
    assert tuple(st) == ("rejected", "excluded")
    conn.close()
