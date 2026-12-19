# -*- coding: utf-8 -*-
"""12-19 复核：两种整篇题单形态（`- ` 列表题 / `1：` 冒号编号）的切题门控与解析。

门控是整篇级的（全库仅命中 7 篇），这里用合成文本锁住：
- 命中时列表项/冒号编号项成题、折行续段并入题干、叙述行/技能行/轮次标题不成题；
- 未命中时普通文档里的 `- ` 要点/编号列表不受影响；
- 题单模式跳过多余的 D2 代码碎片终检（题干里 `3->2->1` 类示例不丢题），非题单仍拦。
"""
from __future__ import annotations

from mianjing_kb.chunker import chunk_v2


def _qs(text: str):
    return [it["q"] for it in chunk_v2(text)["items"]]


def test_bullet_qlist_doc_extracts_questions_and_joins_continuation():
    md = (
        "一面\n"
        "- 自我介绍\n"
        "计算机网络\n"
        "- HTTP 和 HTTPS 的区别?\n"
        "- 有哪些操作系统?\n"
        "- 手撕算法:比如123+234=357,对应两个链表3->2->1,4->3->2(输\n"
        "入),输出结果链表,写一个函数实现\n"
        "- 全程自己讲了很多\n"
        "二面\n"
        "- TCP 三次握手四次挥手\n"
        "- 为什么选择我们公司\n"
    )
    qs = _qs(md)
    assert qs == [
        "自我介绍",
        "HTTP 和 HTTPS 的区别?",
        "有哪些操作系统?",
        "手撕算法:比如123+234=357,对应两个链表3->2->1,4->3->2(输入),输出结果链表,写一个函数实现",
        "TCP 三次握手四次挥手",
        "为什么选择我们公司",
    ]


def test_colon_qlist_doc_extracts_questions_and_joins_continuation():
    md = (
        "面试过程\n"
        "首先做自我介绍,然后面试官提问。\n"
        "1:请写一个能表现出你真实水平的排序算法,包括输入输出\n"
        "写完之后会让你再讲一遍,然后问下时间复杂度\n"
        "2:事务以及事务特性,MyISAM 与InnoDB 区别,并做了几道 SQL 题\n"
        "题目\n"
    )
    qs = _qs(md)
    assert qs == [
        "请写一个能表现出你真实水平的排序算法,包括输入输出写完之后会让你再讲一遍,然后问下时间复杂度",
        "事务以及事务特性,MyISAM 与InnoDB 区别,并做了几道 SQL 题题目",
    ]


def test_bullet_items_in_normal_doc_are_not_questions():
    """普通面经里的 `- ` 要点/技能罗列不触发整篇门控。"""
    md = (
        "1. 说说 HashMap 的扩容机制?\n"
        "答：要点如下。\n"
        "- 负载因子 0.75\n"
        "- 扩容后重新散列\n"
        "- 链表转红黑树\n"
        "2. 介绍一下 ThreadLocal?\n"
        "- 每个线程独立副本\n"
        "- 注意内存泄漏\n"
    )
    qs = _qs(md)
    assert qs and all("负载因子" not in q for q in qs)


def test_bullet_qlist_keeps_arrow_algorithm_stem():
    """题单模式下 `->` 示例不再被 D2 代码碎片终检误杀。"""
    md = (
        "一面\n"
        "- 请手撕:输入3->2->1,输出1->2->3\n"
        "- 讲讲项目\n"
        "- 未来规划\n"
        "- 为什么跳槽\n"
        "- 期望薪资\n"
        "- 有什么问题\n"
        "二面\n"
        "- 职业规划\n"
    )
    qs = _qs(md)
    assert any("3->2->1" in q for q in qs)


def test_bullet_qlist_bold_section_and_narrative_bullets():
    """粗体小节不进题干；叙述性 bullet（基本上/面LZ/等了通知/没有竞赛背景）不成题。"""
    md = (
        "一面\n"
        "- 自我介绍\n"
        "- 聊聊项目经历\n"
        "**C++基础**\n"
        "- C++11?移动语义?\n"
        "- 多态?虚函数?\n"
        "二面\n"
        "- 一面等了10 分钟后通知二面\n"
        "- 简单自我介绍\n"
        "- 基本上简历上的项目问了个遍,比较个性化仅供参考。\n"
        "- 面LZ 的面试官在之后了解到是负责人,问了挺多CV 的东西。\n"
        "- 为什么不做安卓?\n"
        "- 职业规划?\n"
    )
    qs = _qs(md)
    assert qs == ["自我介绍", "聊聊项目经历", "C++11?移动语义?", "多态?虚函数?", "简单自我介绍", "为什么不做安卓?", "职业规划?"]


def test_bullet_qlist_pdf_double_blank_still_joins_continuation():
    """PDF 转文本每行之间本来就有 2 个空行时，折行题干仍要接续（不被当段落边界）。"""
    md = "\n\n".join([
        "一面", "- 手撕算法:输入3->2->1", "输出1->2->3", "二面",
        "- 自我介绍", "- 为什么跳槽", "- 期望薪资", "- 职业规划", "- 有什么问题",
    ]) + "\n"
    qs = _qs(md)
    assert any("3->2->1输出1->2->3" in q for q in qs)


def test_bullet_qlist_double_blank_paragraph_boundary_not_joined():
    """单空行文档里，2 个连续空行后的段落不属于折行题干。"""
    md = (
        "一面\n"
        "- 自我介绍\n"
        "- 为什么跳槽\n"
        "- 期望薪资\n"
        "- 职业规划\n"
        "- 有什么问题\n"
        "- 对面试官有什么想问的\n"
        "\n\n"
        "经历两轮技术面,简单分享一下面试过程。\n"
        "二面\n"
    )
    qs = _qs(md)
    assert qs[-1] == "对面试官有什么想问的"


def test_non_qlist_arrow_question_still_dropped_by_code_fragment():
    """非题单文档不享受跳过：只有一道带 `->` 的编号行仍按代码碎片处理。"""
    md = "1. 请看下面的例子:3->2->1\n"
    assert _qs(md) == []


def test_colon_qlist_keeps_answer_lines_out_of_stem():
    """冒号题单里出现“答：/答案：”时，答案归入 a_text，不能拼进下一题/本题题干。"""
    md = ("面试过程\n"
          "1: 请介绍一下 HashMap 的实现原理?\n"
          "答：数组加链表，链表转红黑树，扩容机制细节很多。\n"
          "2: 请介绍一下 JVM 的内存区域?\n"
          "答：堆、栈、方法区、程序计数器、本地方法栈。\n")
    items = chunk_v2(md)["items"]
    assert [it["q"] for it in items] == [
        "请介绍一下 HashMap 的实现原理?",
        "请介绍一下 JVM 的内存区域?",
    ]
    assert items[0]["a"].startswith("答：数组加链表")
    assert items[1]["a"].startswith("答：堆、栈")


def test_bullet_qlist_keeps_answer_lines_out_of_stem():
    """列表题单里遇到“答案：”时，答案归入 a_text，不丢行也不拼题干。"""
    md = ("一面\n"
          "- 请介绍一下 HashMap 的实现原理?\n"
          "答案：数组加链表，链表转红黑树。\n"
          "- 请介绍一下 JVM 的内存区域?\n"
          "- 说说 TCP 三次握手?\n"
          "- 说说 Redis 持久化方式?\n"
          "二面\n"
          "- 为什么用消息队列?\n"
          "- 死锁的条件有哪些?\n")
    items = chunk_v2(md)["items"]
    assert items[0]["q"] == "请介绍一下 HashMap 的实现原理?"
    assert items[0]["a"] == "答案：数组加链表，链表转红黑树。"
    assert all(not it["a"] for it in items[1:])
