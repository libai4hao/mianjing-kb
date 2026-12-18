# -*- coding: utf-8 -*-
"""D-34：refresh 的 G9 Golden Query 硬门状态。"""
from mianjing_kb import eval_retrieval as ER
from mianjing_kb import refresh as rf


def test_g9_fails_until_golden_queries_are_reviewed(tmp_path, monkeypatch):
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.58, "reviewed_count": 2})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["id"] == "G9" and gate["state"] == "FAIL"
    assert gate["level"] == "硬"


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


def test_g9_fails_on_stale_expectations(tmp_path, monkeypatch):
    """期望项失效＝指标口径漂移，不能当"跑通了"：硬门 FAIL 并点名。"""
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.58, "reviewed_count": 50,
        "stale_expectations": [{"query": "HashMap", "q_norm_hash": "deadbeef"}]})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["state"] == "FAIL" and "stale_expectations=1" in gate["details"]


def test_g9_fails_on_hidden_expectations(tmp_path, monkeypatch):
    """2026-12-18：期望项在库内但被可见性过滤隐藏（rejected/空答案）→ 硬门 FAIL 并点名。"""
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: {
        "queries": 50, "recall_at_5": 0.58, "reviewed_count": 50,
        "hidden_expectations": [{"query": "Redis 数据类型", "q_norm_hash": "f1f33286d0dfcfd5"}]})
    gate = rf.g9_golden_queries(tmp_path / "shadow.db")
    assert gate["state"] == "FAIL" and "hidden_expectations=1" in gate["details"]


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


# ---------------- G9 回归门接入（2026-12-19 评审 P1-4） ----------------
def _golden_res(recalls):
    return {"queries": len(recalls), "recall_at_5": sum(recalls.values()) / len(recalls),
            "reviewed_count": len(recalls),
            "details": [{"query": q, "recall_at_5": v} for q, v in recalls.items()]}


def test_g9_regression_fails_when_baseline_drops(tmp_path, monkeypatch):
    """绝对兜底线（0.52 > 0.40）之上仍能拦住相对上次发布的明显回落。"""
    from mianjing_kb import golden_regress as GR
    base = tmp_path / "golden_baseline.json"
    GR.save_baseline(base, {f"q{i}": 0.6 for i in range(50)}, "kw")
    cur = {f"q{i}": 0.5 for i in range(50)}
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: _golden_res(cur))
    gate = rf.g9_golden_queries(tmp_path / "shadow.db", baseline_path=base)
    assert gate["state"] == "FAIL" and any("均值" in f for f in gate["fails"])
    assert gate["detail"]["per_query"]["q0"] == 0.5


def test_g9_regression_accept_flag_leaves_trace(tmp_path, monkeypatch):
    from mianjing_kb import golden_regress as GR
    base = tmp_path / "golden_baseline.json"
    GR.save_baseline(base, {f"q{i}": 0.6 for i in range(50)}, "kw")
    cur = {f"q{i}": 0.5 for i in range(50)}
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: _golden_res(cur))
    gate = rf.g9_golden_queries(tmp_path / "shadow.db", baseline_path=base,
                                accept_regression="切换嵌入模型 v2")
    assert gate["state"] == "PASS"
    assert gate["detail"]["regression_accepted"] == "切换嵌入模型 v2"
    assert any("regression=accepted" in x for x in gate["details"])


def test_g9_without_baseline_passes(tmp_path, monkeypatch):
    cur = {f"q{i}": 0.5 for i in range(50)}
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: _golden_res(cur))
    gate = rf.g9_golden_queries(tmp_path / "shadow.db",
                                baseline_path=tmp_path / "no_baseline.json")
    assert gate["state"] == "PASS"
    assert any("regression=skipped" in x for x in gate["details"])
