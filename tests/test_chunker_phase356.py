# -*- coding: utf-8 -*-
"""阶段 3/5/6 回归（2026-12-05）。

3：一行两个问句不再被截断；只截「答案：」尾巴，且尾巴进答案首行。
5：T39 全角页码去尾在 NFKC 之后也生效。
6：4 位题号可识别、前缀被剥；小数/文件大小行不得成题。
"""
import unicodedata

from mianjing_kb import chunker


def _items(md):
    return chunker.chunk_v2(md)["items"]


# ---- 阶段 3 ----

def test_unnumbered_two_questions_kept():
    md = "Math.round(11.5) 等于多少？Math.round(-11.5) 等于多少？\n两者分别是 12 和 -11。"
    items = _items(md)
    assert len(items) == 1
    assert items[0]["q"].count("？") == 2, items[0]["q"]
    assert "Math.round(-11.5)" in items[0]["q"]


def test_numbered_and_unnumbered_same_stem():
    line = "Math.round(11.5) 等于多少？Math.round(-11.5) 等于多少？"
    a = _items(f"1. {line}\n答案。")[0]["q"]
    b = _items(f"{line}\n答案。")[0]["q"]
    assert a == b == line


def test_answer_lead_tail_moved_to_answer():
    md = "1. 查看文件内容有哪些命令？答案：cat/less/more。"
    it = _items(md)[0]
    assert it["q"] == "查看文件内容有哪些命令？"
    assert "cat/less/more" in it["a"]


def test_second_question_kept_with_single_question_mark():
    md = "为什么不建议使用？到底应该如何创建线程池呢？\n因为线程创建开销大。"
    it = _items(md)[0]
    assert it["q"].count("？") == 2


def test_long_prose_tail_moved_to_answer():
    """尾巴再长且有「区别/什么」，只要不是问句就并入答案，不能撑长题干。"""
    md = ("1. 守护线程和用户线程有什么区别？区别之一是当最后一个非守护线程结束时，"
          "JVM 会正常退出，而不管当前是否有守护线程在运行。\n答案区。")
    it = _items(md)[0]
    assert it["q"] == "守护线程和用户线程有什么区别？"
    assert "JVM 会正常退出" in it["a"]


def test_short_question_tail_kept():
    """短尾巴是第二个问句时留在题干，不拆题、不丢文本。"""
    md = "1. 你知道半消息吗？RocketMQ 是怎么实现分布式事务消息的？\n先发半消息。"
    it = _items(md)[0]
    assert it["q"].count("？") == 2
    assert "RocketMQ" in it["q"]


def test_numbered_followup_in_tail_not_swallowed():
    """PDF 整段无换行时，问号后的「8、…」是下一题，不能切进答案。"""
    line = ("ACID 与 CAP 中的 C 意思一样吗？我回答一样的，面试官说有点偏差。"
            "8、手撕算法来了。用两个栈实现一个队列。")
    stem, tail = chunker._trim_question_text(line)
    assert tail == ""
    assert stem == line
    md = f"1. {line}\n"
    it = _items(md)[0]
    assert "手撕算法" in it["q"] and "手撕算法" not in it["a"]


def test_tail_of_page_number_residue_cut():
    """`？< 106` 这类页码残渣既无中文也不是续行，切掉。"""
    md = "1. 为什么禁止开发人员使用 isSuccess 作为变量名？ < 106\n规范要求。"
    it = _items(md)[0]
    assert it["q"].endswith("变量名？"), it["q"]
    assert "106" not in it["q"]


# ---- 阶段 5：T39 不实施，锁死现有行为 ----

def test_fullwidth_page_tail_removed_before_nfkc():
    md = "1. 简述 TCP 三次握手的含义１１０\n第一次握手。"
    it = _items(md)[0]
    assert it["q"].endswith("含义"), it["q"]


def test_halfwidth_numeric_tail_kept_after_nfkc():
    """生产链路 NFKC 后 １１０→110，但半角数字收尾多为题干真数值，不得剥。

    抽样 2595 条题干中半角数字收尾 2 例，全为真数值（“一个逻辑记录长度为80”），
    无一是目录页码，故 T39「半角页码去尾」不实施。
    """
    md = unicodedata.normalize("NFKC", "1. 假设一个逻辑记录长度为８０\n答案。")
    it = _items(md)[0]
    assert it["q"].endswith("80"), it["q"]


# ---- 阶段 6 ----

def test_four_digit_numbering_recognized_and_stripped():
    md = "1000. 第1000个数据库索引问题是什么？\nB+ 树。"
    it = _items(md)[0]
    assert not it["q"].startswith("1000")
    assert it["q"] == "第1000个数据库索引问题是什么？"


def test_four_digit_question_list_not_truncated_at_999():
    parts = []
    for i in range(1, 1201):
        parts.append(f"{i}. 第{i}个数据库问题是什么？")
        parts.append(f"这是第{i}题的答案。")
    assert len(_items("\n".join(parts))) == 1200


def test_decimal_and_filesize_lines_not_questions():
    md = "1. 文件多大？\n1135.4 KB / 165949\n1000.00MiB"
    items = _items(md)
    assert len(items) == 1
    assert "KB" in items[0]["a"]
