# -*- coding: utf-8 -*-
"""P1 回归：判断题答案与数值答案不能被水印/页码规则吞掉（2026-12-05）。

复现口径：4 道判断题答案都是「正确」时，旧实现把「正确」判成水印（≤12 字、≥3 次），
整列答案变空、coverage 仍报 1.0；纯数字答案被 RE_PAGE 当成页码同理。
"""
from mianjing_kb import chunker


def _items(md: str):
    return chunker.chunk_v2(md)["items"]


def test_judge_answers_survive_watermark_rule():
    md = "\n".join(f"{i}. 第{i}句话的表述是否正确？\n正确\n" for i in range(1, 5))
    items = _items(md)
    assert len(items) == 4
    assert [it["a"].strip() for it in items] == ["正确"] * 4


def test_yes_no_answers_survive_watermark_rule():
    md = "\n".join(f"{i}. 第{i}句话的表述是否正确？\n是\n" for i in range(1, 5))
    items = _items(md)
    assert [it["a"].strip() for it in items] == ["是"] * 4


def test_english_judge_answers_survive():
    md = "\n".join(f"{i}. Statement {i} is valid?\nTrue\n" for i in range(1, 5))
    items = _items(md)
    assert [it["a"].strip().lower() for it in items] == ["true"] * 4


def test_numeric_answers_survive_page_rule():
    md = ("1. 1+1 等于多少？\n2\n\n2. 4 的平方根是多少？\n2\n\n"
          "3. 二进制 11 是十进制几？\n3\n")
    items = _items(md)
    assert [it["a"].strip() for it in items] == ["2", "2", "3"]


def test_label_watermark_still_removed():
    """收窄后仍要能扣掉真水印：`普通人` 这类版式标签不算答案形态。"""
    md = "\n".join(f"{i}. 第{i}个问题是什么？\n普通人\n" for i in range(1, 5))
    items = _items(md)
    assert all("普通人" not in it["a"] for it in items)


def test_answer_head_dropped_counter_is_zero():
    """新计数器：题干后首行（答案形态）被扣除的数量必须为 0。"""
    md = "\n".join(f"{i}. 第{i}句话的表述是否正确？\n正确\n" for i in range(1, 5))
    assert chunker.chunk_v2(md)["answer_head_dropped"] == 0


def test_answer_head_dropped_counter_counts_real_drops():
    """计数器不是恒零：版式标签被扣时也会记账（why=水印），便于发现口径回退。"""
    md = "\n".join(f"{i}. 第{i}个问题是什么？\n普通人\n" for i in range(1, 5))
    assert chunker.chunk_v2(md)["answer_head_dropped"] == 4
