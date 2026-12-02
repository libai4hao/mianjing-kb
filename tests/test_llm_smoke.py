# -*- coding: utf-8 -*-
"""llm_smoke 抽样回归（候选 R6-8）：库里可用行少于 --n 时不得死循环。"""
import sqlite3
import threading

import pytest

from mianjing_kb import llm_smoke as ls


def _make_db(tmp_path, n_rows):
    p = tmp_path / "kb.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE questions (qid INTEGER PRIMARY KEY, q_text TEXT, "
                "a_text TEXT, qtype TEXT, conf TEXT)")
    types = ["八股", "算法", "HR", "场景", "项目"]
    for i in range(1, n_rows + 1):
        con.execute("INSERT INTO questions VALUES (?,?,?,?,?)",
                    (i, f"面试题{i}？", "答" * 120, types[i % len(types)], "high"))
    con.commit()
    con.close()
    return p


def test_sample_questions_returns_all_when_rows_fewer_than_n(tmp_path):
    """旧实现 while len(picked)<n and rows: rng.choice 在候选耗尽后原地打转（永动循环）。"""
    p = _make_db(tmp_path, 3)
    box = {}

    def work():
        box["picked"] = ls.sample_questions(10, db_path=p)

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(timeout=15)
    if th.is_alive():
        pytest.fail("sample_questions 在候选不足时死循环（R6-8）")
    assert len(box["picked"]) == 3
    assert len({q["qid"] for q in box["picked"]}) == 3      # 不重复


def test_sample_questions_caps_at_n(tmp_path):
    p = _make_db(tmp_path, 30)
    picked = ls.sample_questions(10, db_path=p)
    assert len(picked) == 10
    assert len({q["qid"] for q in picked}) == 10
