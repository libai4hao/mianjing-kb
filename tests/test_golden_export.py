# -*- coding: utf-8 -*-
"""batch_label 金标扩样（T20）：从 questions 分层抽样，跳过已进 golden_labels 的题干。"""
import json

from mianjing_kb import batch_label as bl
from mianjing_kb.kb import db as kbdb

FIXED = {"conf": "low", "extracted_at": "2026-11-26T00:00:00", "q_norm": "", "simhash": 0}


def _seed(conn):
    rows = [
        ("h1", "Java基础", "八股", 3, "[]", "什么是 JVM 的类加载？", "分五步。"),
        ("h2", "Java基础", "八股", 2, "[]", "synchronized 和 ReentrantLock 区别？", "答：…"),
        ("h3", "数据库", "八股", 4, "[]", "MySQL 索引失效的场景有哪些？", "答：…"),
        ("h4", "HR与求职", "HR", 1, "[]", "为什么离职？", "答：…"),
        ("h5", None, "八股", None, None, "没打过 topic 的题？", "答：…"),
    ]
    for i, (h, topic, qtype, diff, tags, q, a) in enumerate(rows):
        conn.execute(
            "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, "
            "qtype, conf, q_norm, q_norm_hash, simhash, extracted_at, topic, difficulty, tags) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("d1", i, q, a, 0, len(q), qtype, FIXED["conf"], q, h, FIXED["simhash"],
             FIXED["extracted_at"], topic, diff, tags))
    conn.execute("INSERT INTO golden_labels (q_norm_hash, q_text, topic_gold, annotator, created_at) "
                 "VALUES ('h3', 'MySQL 索引失效的场景有哪些？', '数据库', 'human', '2026-11-26')")
    conn.commit()


def test_golden_export_stratifies_and_skips_existing(tmp_path):
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    _seed(conn)
    out = tmp_path / "golden_todo.json"
    r = bl.golden_export(conn, 3, out=out, blind_ratio=0)   # 本例只验分层，盲标另有用例
    assert r["sampled"] == 3 and r["strata"] == 2      # 数据库那条已在金标里，整层被跳过
    items = json.loads(out.read_text(encoding="utf-8"))["items"]
    assert all(it["topic_gold"] == "" for it in items)
    assert "h3" not in {it["q_norm_hash"] for it in items}      # 已在金标里的跳过
    assert r["blind"] == 0 and not any(it["blind"] for it in items)
    assert {it["current"]["topic"] for it in items} == {"Java基础", "HR与求职"}
    assert "h5" not in {it["q_norm_hash"] for it in items}      # 没 topic 的行不进金标
    conn.close()


def test_golden_export_dedupes_same_hash_across_docs(tmp_path):
    """同一道题出现在多篇 md 里只算一条：清单重复 hash 会被 golden_load 整批拒绝。"""
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    _seed(conn)
    # 同题干（同 hash）在另一篇文档里再来一行
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, "
        "qtype, conf, q_norm, q_norm_hash, simhash, extracted_at, topic, difficulty, tags) "
        "VALUES ('d2', 0, '什么是 JVM 的类加载？', '分五步。', 0, 10, '八股', ?, "
        "'什么是 JVM 的类加载？', 'h1', 0, ?, 'Java基础', 3, '[]')",
        (FIXED["conf"], FIXED["extracted_at"]))
    conn.commit()
    out = tmp_path / "golden_todo.json"
    r = bl.golden_export(conn, 5, out=out)
    items = json.loads(out.read_text(encoding="utf-8"))["items"]
    hashes = [it["q_norm_hash"] for it in items]
    assert len(hashes) == len(set(hashes)) == r["sampled"] == 3   # h1/h2/h4（h3 已在金标、h5 无 topic）
    assert hashes.count("h1") == 1

    # 直接喂回灌也不会因重复被拒
    for it in items:
        it["topic_gold"] = "Java基础"
    out.write_text(json.dumps({"sampled": len(items), "items": items}, ensure_ascii=False),
                   encoding="utf-8")
    assert bl.golden_load(conn, out, annotator="assistant-review")["ok"] is True
    conn.close()


def test_golden_export_refuses_to_overwrite_pending(tmp_path):
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    _seed(conn)
    out = tmp_path / "golden_todo.json"
    assert bl.golden_export(conn, 2, out=out)["sampled"] == 2
    again = bl.golden_export(conn, 2, out=out)
    assert again["ok"] is False and "已存在待回灌" in again["note"]
    conn.close()
