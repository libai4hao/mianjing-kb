# -*- coding: utf-8 -*-
from mianjing_kb.review_candidates import evaluate_row, select_candidates


def test_conv_start_question_is_dropped():
    row = {"qid": "1", "flags": "conv_start", "q_text": "那么我们如何保证线程安全？"}
    assert evaluate_row(row)["decision"] == "dropped"
    assert evaluate_row(row)["reasons"] == ["conv_start_question_like"]


def test_conv_start_non_question_stays_candidate():
    row = {"qid": "2", "flags": "conv_start", "q_text": "那么我们来看一下 HashMap 的底层结构"}
    ev = evaluate_row(row)
    assert ev["decision"] == "candidate"
    assert ev["reasons"] == ["conv_start_non_question"]


def test_hint_only_is_not_primary_candidate():
    row = {"qid": "3", "flags": "hint_colon_noask", "q_text": "特性：高并发"}
    assert evaluate_row(row)["decision"] == "hint_only"
    out = select_candidates([row], {3: "h1"})
    assert out["counts"]["candidate_groups"] == 0
    assert out["counts"]["hint_only"] == 1


def test_aggregate_by_q_norm_hash_prefers_registered_source():
    rows = [
        {"qid": "10", "flags": "old_shortlist", "doc_hash": "orphan", "answer_source": "llm", "q_text": "HashMap 扩容"},
        {"qid": "11", "flags": "old_shortlist", "doc_hash": "src", "answer_source": "", "q_text": "HashMap 扩容？"},
    ]
    out = select_candidates(rows, {10: "h", 11: "h"}, {"src"})
    assert out["counts"]["candidate_groups"] == 1
    rep = out["candidates"][0]
    assert rep["qid"] == "11"
    assert rep["dup_count"] == 2
    assert rep["group_qids"] == "10|11"
