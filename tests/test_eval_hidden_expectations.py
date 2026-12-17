# -*- coding: utf-8 -*-
"""2026-12-18：金标期望项被检索可见性过滤隐藏（hidden_expectations）的检测。

`_live_qnorm` 只查 q_norm_hash 在库里存不存在，抓不到"行在库内但 answer_state=rejected
或答案为空、检索永远拿不到"的期望。`_visible_qnorm` 按与 `search._visibility_filter`
同口径补上这一盲区：命中隐藏期望 → 不进 stale 剔除分母、指标如实记 0，但显式点名，
`--strict-expectations` 下按"无法评估"退出 2。
"""
import json
import sqlite3

from mianjing_kb import eval_retrieval as R
from mianjing_kb import search as S


def _mini_db(db, with_state=True):
    con = sqlite3.connect(str(db))
    if with_state:
        con.executescript("""
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       q_key TEXT, q_norm_hash TEXT, answer_state TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
INSERT INTO questions VALUES(1, 'd1', 'Redis 持久化 RDB 与 AOF', 'RDB 是快照，AOF 是命令日志。',
                            'd1:vis1', 'vis1', 'ok');
INSERT INTO questions VALUES(2, 'd1', 'Redis 数据类型有哪些', '',
                            'd1:hid1', 'hid1', 'rejected');
INSERT INTO questions VALUES(3, 'd1', 'Redis 集群脑裂', '   ',
                            'd1:hid2', 'hid2', 'ok');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (1, 'Redis 持久化 RDB 与 AOF', 'RDB 是快照，AOF 是命令日志。');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (2, 'Redis 数据类型有哪些', '');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (3, 'Redis 集群脑裂', '   ');
""")
    else:
        con.executescript("""
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       q_key TEXT, q_norm_hash TEXT);
INSERT INTO questions VALUES(1, 'd1', 'Redis 持久化 RDB 与 AOF', 'RDB 是快照。', 'd1:vis1', 'vis1');
INSERT INTO questions VALUES(2, 'd1', 'Redis 数据类型有哪些', '', 'd1:hid1', 'hid1');
""")
    con.commit()
    con.close()


def test_visible_qnorm_excludes_rejected_and_blank_rows(tmp_path):
    db = tmp_path / "mini.db"
    _mini_db(db)
    con = sqlite3.connect(str(db))
    assert R._visible_qnorm(con, ["vis1", "hid1", "hid2"]) == {"vis1"}
    assert R._visible_qnorm(con, []) is None          # 空键集＝没判过，不是"全不可见"
    con.close()


def test_visible_qnorm_degrades_only_on_missing_column(tmp_path):
    import pytest

    con = sqlite3.connect(tmp_path / "no_col.db")
    con.execute("CREATE TABLE questions(qid INTEGER, q_text TEXT)")
    con.commit()
    assert R._visible_qnorm(con, ["vis1"]) is None    # 缺 q_norm_hash 列 → 没判过
    con.close()

    con2 = sqlite3.connect(tmp_path / "no_table.db")
    with pytest.raises(sqlite3.OperationalError):
        R._visible_qnorm(con2, ["vis1"])
    con2.close()


def test_older_db_without_answer_state_still_checks_blank_answer(tmp_path):
    db = tmp_path / "old.db"
    _mini_db(db, with_state=False)
    con = sqlite3.connect(str(db))
    # 无 answer_state 列时只按空答案过滤；vis1 有答案、hid1 空答案
    assert R._visible_qnorm(con, ["vis1", "hid1"]) == {"vis1"}
    con.close()


def test_hidden_expectation_is_named_not_dropped_from_denominator(tmp_path, monkeypatch):
    db = tmp_path / "mini.db"
    _mini_db(db)
    monkeypatch.setattr(S, "keyword_search", lambda con, q, **k: [])
    monkeypatch.setattr(S, "hybrid_search", lambda con, q, **k: [])
    res = R.evaluate_golden(db, [
        {"query": "Redis 数据类型", "expect_q_keys": ["hid1"], "reviewed": True},
        {"query": "Redis 持久化", "expect_q_keys": ["vis1"], "reviewed": True},
    ], k=10, mode="kw")
    assert res["visibility_checked"] is True
    assert res["stale_expectations"] == []             # 行在库里，不是 stale
    assert res["hidden_expectations"] == [{"query": "Redis 数据类型", "q_norm_hash": "hid1"}]
    assert res["scored_queries"] == 2                  # 隐藏期望不剔分母 → 指标如实偏低
    assert res["recall_at_5"] == 0.0


def test_blank_answer_row_counts_as_hidden(tmp_path, monkeypatch):
    db = tmp_path / "mini.db"
    _mini_db(db)
    monkeypatch.setattr(S, "keyword_search", lambda con, q, **k: [])
    res = R.evaluate_golden(db, [
        {"query": "Redis 集群脑裂", "expect_q_keys": ["hid2"], "reviewed": True},
    ], k=10, mode="kw")
    assert res["hidden_expectations"] == [{"query": "Redis 集群脑裂", "q_norm_hash": "hid2"}]


def test_cli_strict_expectations_exits_2_on_hidden(tmp_path, monkeypatch, capsys):
    db = tmp_path / "mini.db"
    _mini_db(db)
    monkeypatch.setattr(S, "keyword_search", lambda con, q, **k: [])
    monkeypatch.setattr(R, "load_queries", lambda p: [
        {"query": "Redis 数据类型", "expect_q_keys": ["hid1"], "reviewed": True}])
    rc = R.main(["--db", str(db), "--golden", str(tmp_path / "g.yaml"),
                 "--mode", "kw", "--min-recall", "0.0", "--strict-expectations"])
    assert rc == 2
    out = capsys.readouterr().out
    assert any("hidden_expectations" in ln for ln in out.splitlines())
    # 不带严格开关：只提示，不改变退出码（recall 0.0 >= 0.0）
    rc2 = R.main(["--db", str(db), "--golden", str(tmp_path / "g.yaml"),
                  "--mode", "kw", "--min-recall", "0.0"])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert any('"hidden_expectations": [' in ln for ln in out2.splitlines())
    assert json.loads([ln for ln in out2.splitlines() if ln.startswith('{"warning"')][0])[
        "hidden_expectations"][0]["q_norm_hash"] == "hid1"
