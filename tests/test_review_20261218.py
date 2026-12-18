# -*- coding: utf-8 -*-
from pathlib import Path

from mianjing_kb import chunk_gold, chunker

FIRST = "线程池的核心参数有哪些？\n\n核心线程数、最大线程数、队列。\n\n"


def test_split_answer_does_not_repeat_stem():
    items = chunker.chunk_v2(FIRST + "什么是AOP？\n\n面向切面编程。\n")["items"]
    assert items[1]["a"].strip() == "面向切面编程。"


def test_unanswered_short_question_has_empty_answer():
    items = chunker.chunk_v2(FIRST + "什么是IOC？\n")["items"]
    assert not items[1]["a"].strip()


def test_split_answer_continuation_stem_not_in_answer():
    items = chunker.chunk_v2(FIRST + "考点：接口是否\n可继承的？\n\n面向对象。\n")["items"]
    assert items[1]["q"] == "接口是否可继承的？"
    assert items[1]["a"].strip() == "面向对象。"
    assert "考点" not in items[1]["a"] and "可继承" not in items[1]["a"]


def test_split_answer_keeps_inline_tail_without_stem():
    _, items = chunker._split_answers(FIRST + "考点：什么是AOP？答案：面向切面编程。\n", 0)
    assert items[0]["q"] == "什么是AOP？"
    assert items[0]["a"].strip() == "答案：面向切面编程。"
    assert "考点" not in items[0]["a"] and "什么是AOP" not in items[0]["a"]

    _, items = chunker._split_answers(
        FIRST + "什么是AOP？面向切面编程是解耦横切关注点的技术。\n", 0)
    assert items[0]["q"] == "什么是AOP？"
    assert items[0]["a"].strip() == "面向切面编程是解耦横切关注点的技术。"


def test_macro_f1_counts_total_miss(monkeypatch):
    text = "这一段只是普通叙述，没有任何问题。\n"
    monkeypatch.setattr(chunk_gold, "_text_for_doc", lambda *a: text)
    doc = {"status": "ok", "doc_shape": "x", "split": "dev",
           "text_sha256": chunk_gold._digest_text(text)}
    gold = {"doc_hash": "m", "q_line_start": 1, "unit_type": "question", "is_question": 1}
    res = chunk_gold.score_gold({"docs": {"m": doc}, "items": [gold]}, None, Path("."))
    assert res["summary"]["macro_f1"] == 0.0
