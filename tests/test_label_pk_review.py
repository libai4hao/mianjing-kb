# -*- coding: utf-8 -*-
"""label_facts 主键复审条件换数据源（2026-12-16 复核 P1）：用 questions 查同题干跨 topic。"""
from mianjing_kb import batch_label as bl
from mianjing_kb.kb import db


def _doc(conn, dh, topic, status="classified"):
    conn.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at, topic) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (dh, dh + "0" * 48, dh + ".md", ".md", 1, f"/x/{dh}.md", "d", status, "t", "now", "now",
         topic))


def _q(conn, dh, seq, q_norm, q_norm_hash, topic=""):
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, q_norm, "
        "q_norm_hash, simhash, extracted_at, topic) VALUES (?,?,?,?,0,1,?,?,0,'now',?)",
        (dh, seq, q_norm, "答", q_norm, q_norm_hash, topic))


def test_short_stem_cross_topic_detected(tmp_path):
    conn = db.connect(tmp_path / "kb.sqlite")
    _doc(conn, "d1", "MySQL")
    _doc(conn, "d2", "Redis")
    _q(conn, "d1", 1, "了解吗", "h_short", topic="MySQL")
    _q(conn, "d2", 1, "了解吗", "h_short", topic="Redis")
    conn.commit()
    out = bl.label_facts_pk_review(conn)
    assert out["verdict"] == "REVIEW"
    assert out["short_stem_cross_topic"] == 1
    assert out["samples"]["short"][0]["q_norm_hash"] == "h_short"
    conn.close()


def test_single_topic_is_ok(tmp_path):
    conn = db.connect(tmp_path / "kb.sqlite")
    _doc(conn, "d1", "MySQL")
    _doc(conn, "d2", "MySQL")
    _q(conn, "d1", 1, "什么是索引", "h1", topic="MySQL")
    _q(conn, "d2", 1, "什么是索引", "h1", topic="MySQL")
    conn.commit()
    out = bl.label_facts_pk_review(conn)
    assert out["verdict"] == "OK"
    assert out["cross_topic_stems"] == 0
    conn.close()
