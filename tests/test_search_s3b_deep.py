# -*- coding: utf-8 -*-
"""S3b-deep：窄口语归一 + 向量 OOV 碰撞降级 的回归用例。"""
from __future__ import annotations

from mianjing_kb import search as S


def test_query_colloquial_normalize_is_narrow():
    assert S.normalize_query_text("redis锁过期了咋办") == "redis锁过期了怎么办"
    assert S.normalize_query_text("这咋整") == "这怎么办"
    # 不泛化"啥→什么"：var03 实测泛化后会跌出 top20
    assert S.normalize_query_text("redis有啥优点缺点") == "redis有啥优点缺点"


def _kw_row(qid):
    return {"qid": qid, "q_key": f"d{qid}:s{qid}", "q_text": f"问题{qid}",
            "a_text": f"答{qid}", "topic": "t", "rrf": 0.0}


def test_oov_collision_degrades_to_keyword_when_precise_thin(monkeypatch):
    monkeypatch.setattr(S, "has_vec_table", lambda con: True)
    monkeypatch.setattr(S, "keyword_search", lambda *a, **k: [_kw_row(i) for i in (1, 2, 3)])
    monkeypatch.setattr(S, "vector_search", lambda *a, **k: [
        {"qid": 9, "q_key": "d9:s9", "q_text": "Two Sum", "a_text": "", "distance": 0.0},
        {"qid": 8, "q_key": "d8:s8", "q_text": "Bloom Filter", "a_text": "", "distance": 0.0},
    ])
    diag: dict = {}
    rows = S.hybrid_search(object(), "GET POST", 5, pool=10, dedupe=False, diagnostics=diag)
    assert [r["qid"] for r in rows] == [1, 2, 3]
    assert diag["vector"] == "oov_collision_kw_only"
    assert diag["relevance_checked"] is False
    assert diag.get("insufficient") is not True


def test_oov_collision_keeps_vector_when_precise_rich(monkeypatch):
    rows5 = [_kw_row(i) for i in range(1, 6)]

    def fake_kw(*a, **k):
        # 关掉 ngram 的精确层返回 5 条（>= 阈值），主路径也返回 5 条
        return rows5

    monkeypatch.setattr(S, "has_vec_table", lambda con: True)
    monkeypatch.setattr(S, "keyword_search", fake_kw)
    monkeypatch.setattr(S, "vector_search", lambda *a, **k: [
        {"qid": 9, "q_key": "d9:s9", "q_text": "Spring Boot", "a_text": "", "distance": 0.0},
        {"qid": 8, "q_key": "d8:s8", "q_text": "Spring Boot 是什么", "a_text": "", "distance": 0.0},
    ])
    diag: dict = {}
    out = S.hybrid_search(object(), "Spring Boot", 5, pool=10, dedupe=False, diagnostics=diag)
    assert diag["vector"] == "ok"
    assert diag["relevance_checked"] is True
    assert len(out) == 5
    # 向量路未被丢弃：它的两条结果参与融合并留在前 5
    assert {8, 9} <= {r["qid"] for r in out}
