# -*- coding: utf-8 -*-
"""D-34：refresh 的 G9 Golden Query 软门状态。"""
from mianjing_kb import eval_retrieval as ER
from mianjing_kb import refresh as rf


def test_g9_warns_until_golden_queries_are_reviewed(tmp_path, monkeypatch):
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.58, "reviewed_count": 2})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["id"] == "G9" and gate["state"] == "WARN"
    assert gate["level"] == "软"


def test_g9_fails_when_reviewed_recall_drops(tmp_path, monkeypatch):
    """2026-12-15：下限从 0.10 提到 0.40（口径修正后实测 kw 0.50 / hybrid 0.58）。"""
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.2, "reviewed_count": 50})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["state"] == "FAIL"
    assert "0.4" in gate["fails"][0]


def test_g9_passes_when_reviewed_recall_meets_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.58, "reviewed_count": 50})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["state"] == "PASS"


def test_g9_warns_on_stale_expectations(tmp_path, monkeypatch):
    """期望项失效＝指标口径漂移，不能当"跑通了"：降级 WARN 并点名。"""
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.58, "reviewed_count": 50,
        "stale_expectations": [{"query": "HashMap", "q_norm_hash": "deadbeef"}]})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["state"] == "WARN" and "stale_expectations=1" in gate["details"]


def test_g9_warns_on_hidden_expectations(tmp_path, monkeypatch):
    """2026-12-18：期望项在库内但被可见性过滤隐藏（rejected/空答案）→ 同 stale 降级 WARN 并点名。"""
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.58, "reviewed_count": 50,
        "hidden_expectations": [{"query": "Redis 数据类型", "q_norm_hash": "f1f33286d0dfcfd5"}]})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["state"] == "WARN" and "hidden_expectations=1" in gate["details"]


def test_g9_fails_when_evaluator_raises(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db boom")

    monkeypatch.setattr(ER, "evaluate_golden", boom)
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["state"] == "FAIL" and "db boom" in gate["fails"][0]


# ---------------- 存活校验的降级条件（2026-12-15 复核） ----------------
def test_live_qnorm_only_degrades_on_missing_column(tmp_path):
    """缺列才退 None；其它 SQL 错误必须抛出去——否则真实故障会被报成"没判过"。"""
    import sqlite3

    import pytest

    con = sqlite3.connect(tmp_path / "no_col.db")
    con.execute("CREATE TABLE questions(qid INTEGER, q_text TEXT)")
    con.commit()
    assert ER._live_qnorm(con, ["qn1"]) is None        # 缺 q_norm_hash 列 → 没判过
    con.close()

    # questions 表整张不存在不是"缺列"：必须抛，不能静默退化成"没判过"
    con2 = sqlite3.connect(tmp_path / "no_table.db")
    with pytest.raises(sqlite3.OperationalError):
        ER._live_qnorm(con2, ["qn1"])
    con2.close()


def test_live_full_keys_only_degrades_on_missing_columns(tmp_path):
    import sqlite3

    import pytest

    con = sqlite3.connect(tmp_path / "ok.db")
    con.execute("CREATE TABLE questions(q_norm_hash TEXT, doc_hash TEXT, q_key TEXT)")
    con.execute("INSERT INTO questions VALUES('qn1','dh1','dh1:qn1')")
    con.commit()
    assert ER._live_full_keys(con, ["qn1"]) == {"qn1": ["dh1:qn1"]}
    con.close()

    con2 = sqlite3.connect(tmp_path / "no_qkey.db")
    con2.execute("CREATE TABLE questions(q_norm_hash TEXT, doc_hash TEXT)")
    con2.execute("INSERT INTO questions VALUES('qn1','dh1')")
    con2.commit()
    assert ER._live_full_keys(con2, ["qn1"]) is None    # 缺 q_key 列 → 没判过
    con2.close()

    con3 = sqlite3.connect(tmp_path / "no_table.db")
    with pytest.raises(sqlite3.OperationalError):
        ER._live_full_keys(con3, ["qn1"])
    con3.close()
