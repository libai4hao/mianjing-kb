# -*- coding: utf-8 -*-
"""eval_retrieval 退出码语义回归（评审 T72）：1=不达标 / 2=无法评估。

`--mode vec` 向量通道不可用（模型/扩展缺失）时必须返回 2 并给结构化错误，
不能抛栈——否则调用方分不清"不达标"与"无法评估"。
"""
import json
import sqlite3

from mianjing_kb import eval_retrieval as R
from mianjing_kb import search as S


def _mini_db(db):
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    con.executescript("""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, mirror_hash TEXT, content TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER,
                       tags_json TEXT, position TEXT, quality TEXT, q_key TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
INSERT INTO documents VALUES('d1', 'MySQL.pdf');
INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, q_key)
VALUES (1, 'd1', 'MySQL 索引为什么用 B+ 树', '叶子节点链表。', '八股', 'MySQL', 3, 'd1:q1');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (1, 'MySQL 索引为什么用 B+ 树', '叶子节点链表。');
""")
    con.commit()
    con.close()


def _vec_unavailable(*_a, **_k):
    raise S.VectorUnavailable("向量模型不可用：模拟")


def _last_json_line(out: str) -> dict:
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_golden_vec_unavailable_returns_2_not_traceback(tmp_path, monkeypatch, capsys):
    """T72：--mode vec 向量不可用时必须 return 2（无法评估），不得抛栈。"""
    db = tmp_path / "mini.db"
    _mini_db(db)
    monkeypatch.setattr(R, "load_queries", lambda p: [
        {"query": "MySQL 索引", "expect_q_keys": ["d1:q1"], "reviewed": False}])
    monkeypatch.setattr(S, "vector_search", _vec_unavailable)
    rc = R.main(["--db", str(db), "--golden", str(tmp_path / "g.yaml"), "--mode", "vec"])
    assert rc == 2
    assert "error" in _last_json_line(capsys.readouterr().out)


def test_demo_vec_unavailable_returns_2_not_traceback(tmp_path, monkeypatch, capsys):
    """T72：demo 口径（--queries）走 vec 时同样必须 return 2，而不是抛栈。"""
    db = tmp_path / "mini.db"
    _mini_db(db)
    monkeypatch.setattr(R, "load_queries", lambda p: [
        {"q": "MySQL 索引", "expect_any": ["B+ 树"]}])
    monkeypatch.setattr(S, "vector_search", _vec_unavailable)
    rc = R.main(["--db", str(db), "--queries", str(tmp_path / "q.yaml"), "--mode", "vec"])
    assert rc == 2
    assert "error" in _last_json_line(capsys.readouterr().out)


def test_kw_below_min_recall_still_returns_1(tmp_path, monkeypatch):
    """退出码语义不得被 T72 的兜底洗掉：kw 模式不达标仍是 1（不是 2）。"""
    db = tmp_path / "mini.db"
    _mini_db(db)
    monkeypatch.setattr(R, "load_queries", lambda p: [
        {"query": "唐宋八大家", "expect_q_keys": ["d1:q1"], "reviewed": False}])
    rc = R.main(["--db", str(db), "--golden", str(tmp_path / "g.yaml"),
                 "--mode", "kw", "--min-recall", "0.9"])
    assert rc == 1
