# -*- coding: utf-8 -*-
"""S3b 检索召回优化（宽池 + keyword 权重）的回归用例。"""
from __future__ import annotations

from mianjing_kb import search as S
from mianjing_kb.search import (
    HYBRID_KW_WEIGHT,
    RAG_FUSED_MAX,
    RAG_ROUTE_POOL,
    rag_contexts,
    rrf_fuse,
)


def test_rrf_fuse_default_equal_and_weighted():
    # 等权：a 的第 1 名 > b 的第 1 名（同分时按插入顺序 a 在前）
    assert [qid for qid, _ in rrf_fuse([1], [2])] == [1, 2]
    # b 路加权后能反超：1.0/(60+1) < 1.5/(60+1)
    assert [qid for qid, _ in rrf_fuse([1], [2], weight_a=1.0, weight_b=1.5)] == [2, 1]
    # 默认权重不变（向后兼容）
    assert [qid for qid, _ in rrf_fuse([1], [2], k=60)] == [1, 2]


def test_rag_contexts_uses_widened_pool_and_fused_cap(monkeypatch):
    captured = {}

    def fake_hybrid(con, query, limit, *a, **kw):
        captured["limit"] = limit
        captured["pool"] = kw.get("pool")
        return []

    monkeypatch.setattr(S, "hybrid_search", fake_hybrid)
    out = rag_contexts(object(), "任意查询", 12)
    assert out["contexts"] == []
    assert captured["limit"] == min(12 * 4, RAG_FUSED_MAX) == 48
    assert captured["pool"] == max(RAG_ROUTE_POOL, 48) == RAG_ROUTE_POOL
    # limit 更大时融合候选仍受 RAG_FUSED_MAX 封顶
    rag_contexts(object(), "任意查询", 20)
    assert captured["limit"] == RAG_FUSED_MAX
    assert captured["pool"] == RAG_ROUTE_POOL


def test_hybrid_search_downweights_keyword_route(monkeypatch):
    """hybrid 主路径把 keyword 路的 RRF 权重设为 HYBRID_KW_WEIGHT（向量路 1.0）。"""
    seen = {}
    real_fuse = S.rrf_fuse

    def spy(rank_a, rank_b, k=S.RRF_K, **kw):
        seen.update(kw)
        return real_fuse(rank_a, rank_b, k=k, **kw)

    monkeypatch.setattr(S, "rrf_fuse", spy)
    monkeypatch.setattr(S, "has_vec_table", lambda con: True)
    monkeypatch.setattr(S, "keyword_search", lambda *a, **k: [
        {"qid": 1, "q_key": "d1:s1", "q_text": "问题一", "a_text": "答一", "topic": "t", "rrf": 0.0},
    ])
    monkeypatch.setattr(S, "vector_search", lambda *a, **k: [
        {"qid": 2, "q_key": "d2:s2", "q_text": "问题二", "a_text": "答二", "topic": "t", "distance": 0.1},
    ])
    rows = S.hybrid_search(object(), "测试", 5, pool=10, dedupe=False)
    assert seen.get("weight_a") == HYBRID_KW_WEIGHT
    assert len(rows) == 2
