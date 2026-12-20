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


# ---------- 2026-12-20 复核补丁：嵌套子列表 / 答案区 bullet 不成题；门控只算一次 ----------

_NESTED_TAIL = (
    "- JVM 垃圾回收算法有哪些\n"
    "- MySQL 索引为什么用 B+ 树\n"
    "- 线程池的核心参数有哪些\n"
    "二面\n"
    "- TCP 三次握手的过程是什么\n"
)


def test_bullet_qlist_nested_sub_bullets_are_answer_not_questions():
    md = (
        "一面\n"
        "\n"
        "- 讲讲 HashMap 的底层实现原理\n"
        "    - 数组加链表\n"
        "    - 红黑树\n"
        "- Redis 持久化方式有哪些\n"
        "  - RDB\n"
        "  - AOF\n"
        + _NESTED_TAIL
    )
    items = chunk_v2(md)["items"]
    assert [it["q"] for it in items] == [
        "讲讲 HashMap 的底层实现原理",
        "Redis 持久化方式有哪些",
        "JVM 垃圾回收算法有哪些",
        "MySQL 索引为什么用 B+ 树",
        "线程池的核心参数有哪些",
        "TCP 三次握手的过程是什么",
    ]
    assert "数组加链表" in items[0]["a"] and "红黑树" in items[0]["a"]
    assert "RDB" in items[1]["a"] and "AOF" in items[1]["a"]


def test_bullet_qlist_answer_lead_followed_by_bullets_stays_in_answer():
    """`答：` 之后的缩进 `-` 要点归上一题答案区（12-20 答案行归属修复的补洞）。"""
    md = (
        "一面\n"
        "- 讲讲 HashMap 的底层实现原理\n"
        "  答：数组加链表加红黑树\n"
        "  - 数组长度为2的幂\n"
        "  - 链表长度超过8转红黑树\n"
        "- 说明一下 TCP 三次握手的过程\n"
        "- 注意力机制是什么\n"
        "- MySQL 索引为什么用 B+ 树\n"
        "- Redis 持久化方式有哪些\n"
        "二面\n"
        "- 线程池的核心参数有哪些\n"
    )
    items = chunk_v2(md)["items"]
    qs = [it["q"] for it in items]
    assert "数组长度为2的幂" not in qs and "链表长度超过8转红黑树" not in qs
    assert qs[:3] == ["讲讲 HashMap 的底层实现原理", "说明一下 TCP 三次握手的过程", "注意力机制是什么"]
    assert "链表长度超过8转红黑树" in items[0]["a"]


def test_bullet_qlist_sub_bullets_under_narrative_parent_do_not_become_questions():
    md = (
        "一面\n"
        "- 全程自己讲了很多\n"
        "    - Spring 事务传播行为有哪些\n"
        "- 讲讲 HashMap 的底层实现原理\n"
        + _NESTED_TAIL
    )
    qs = _qs(md)
    assert "Spring 事务传播行为有哪些" not in qs
    assert qs[0] == "讲讲 HashMap 的底层实现原理"


def test_bullet_qlist_flat_indented_list_is_still_all_questions():
    """整体缩进一致（相对缩进为 0）的题单不能被误判成子列表。"""
    md = (
        "一面\n"
        "  - 讲讲 HashMap 的底层实现原理\n"
        "  - Redis 持久化方式有哪些\n"
        "  - JVM 垃圾回收算法有哪些\n"
        "  - MySQL 索引为什么用 B+ 树\n"
        "  - 线程池的核心参数有哪些\n"
        "二面\n"
        "  - TCP 三次握手的过程是什么\n"
    )
    assert len(_qs(md)) == 6


def test_bullet_qlist_tab_indented_sub_bullets():
    md = (
        "一面\n"
        "- 讲讲 HashMap 的底层实现原理\n"
        "\t- 数组加链表\n"
        + _NESTED_TAIL
    )
    qs = _qs(md)
    assert "数组加链表" not in qs and len(qs) == 5


def test_chunk_exposes_single_qlist_gate_result():
    """chunk_v2 复用 chunk() 的门控结果，不再用另一套行集重判。"""
    from mianjing_kb.chunker import chunk

    qlist = "一面\n- A 是什么\n- B 是什么\n- C 是什么\n- D 是什么\n- E 是什么\n- F 是什么\n二面\n- G 是什么\n"
    assert chunk(qlist, split_long=False)["qlist_mode"] is True
    assert chunk(qlist)["qlist_mode"] is True
    plain = "1. 什么是 A？\n答：aaa\n2. 什么是 B？\n答：bbb\n"
    assert chunk(plain, split_long=False)["qlist_mode"] is False


def test_detect_strategy_dispatches_bullet_colon_and_default():
    """形态判定集中到 detect_chunk_strategy，chunk() 按 mode 分发整篇题单扫描。"""
    from mianjing_kb.chunker import detect_chunk_strategy

    bullet = list("一面\n- A 是什么\n- B 是什么\n- C 是什么\n- D 是什么\n- E 是什么\n- F 是什么\n二面\n- G 是什么".splitlines())
    colon = ["面试过程", "1: 请介绍一下 HashMap 的实现原理?", "2: 请介绍一下 JVM 的内存区域?"]
    plain = ["1. 什么是 A？", "答：aaa", "2. 什么是 B？", "答：bbb"]
    sb = detect_chunk_strategy(bullet)
    sc = detect_chunk_strategy(colon)
    sp = detect_chunk_strategy(plain)
    assert (sb.mode, sb.is_qlist) == ("bullet_qlist", True)
    assert (sc.mode, sc.is_qlist) == ("colon_qlist", True)
    assert (sp.mode, sp.is_qlist) == ("default", False)
    assert sp.qlist_para_gap == 2
    # PDF 双空行题单：para_gap 随主导行距抬高（闭包进策略，不再散落主循环）。
    spaced = "\n\n\n".join(bullet).splitlines()
    assert detect_chunk_strategy(spaced).qlist_para_gap == 3


def test_qlist_strategy_scan_matches_chunk_output():
    """策略扫描函数独立调用即可产出与 chunk() 一致的题单题界。"""
    from mianjing_kb.chunker import (
        _scan_bullet_qlist_lines,
        _split_inline_hierarchical_lines,
        chunk,
        detect_chunk_strategy,
    )

    md = (
        "一面\n"
        "- 讲讲 HashMap 的底层实现原理\n"
        "    - 数组加链表\n"
        "- Redis 持久化方式有哪些\n"
        "- JVM 垃圾回收算法有哪些\n"
        "- MySQL 索引为什么用 B+ 树\n"
        "- 线程池的核心参数有哪些\n"
        "二面\n"
        "- TCP 三次握手的过程是什么\n"
    )
    lines, _ = _split_inline_hierarchical_lines(md)
    st = detect_chunk_strategy(lines)
    kinds = ["text"] * len(lines)
    bounds: list = []
    consumed: set = set()
    _scan_bullet_qlist_lines(lines, kinds, bounds, consumed, st.qlist_para_gap)
    res = chunk(md, split_long=False)
    qs_from_bounds = [bd["parts"][-1][1] for bd in bounds]
    assert qs_from_bounds == [b["q_text"] for b in res["blocks"] if b["q_text"]]
    assert len(qs_from_bounds) == 6
