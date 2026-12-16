# -*- coding: utf-8 -*-
"""文件名主题规则词边界回归（2026-12-16 复核 #12）。

子串匹配缺词边界会误判：
- Serverless.md 命中 title_only 的 Less → 前端
- positional encoding.md 命中 title_only 的 position → 前端
- 神经网络.md 命中 rules 的裸「网络」→ 计算机网络
- synchronized... 命中 HR（IGNORECASE 下 c-hr-onized）→ HR与求职
- 菜鸟网络-Java初级 命中裸「网络」抢在 Java 之前
"""
from mianjing_kb.classify import Rules


def test_ascii_word_boundary_rejects_substring():
    rules = Rules()
    assert rules.topic("x/Serverless.md")[0] != "前端"
    assert rules.topic("x/positional encoding.md")[0] != "前端"
    assert rules.topic("x/12、说说synchronized关键字的底层原理是什么？.doc")[0] != "HR与求职"


def test_network_rule_no_longer_matches_generic_network_words():
    rules = Rules()
    assert rules.topic("x/神经网络.md")[0] != "计算机网络"
    assert rules.topic("x/新浪网络编辑笔试.pdf")[0] != "计算机网络"


def test_network_rule_still_matches_real_corpus_names():
    rules = Rules()
    assert rules.topic("x/JavaGuide-计算机网络.md")[0] == "计算机网络"
    assert rules.topic("x/2020面试题总结网络篇.pdf")[0] == "计算机网络"
    # 菜鸟网络不再被计算机网络抢走，归到 Java 基础
    assert rules.topic("x/大厂真题之菜鸟网络-Java初级.pdf")[0] == "Java基础"


def test_frontend_rules_still_match_intended_names():
    rules = Rules()
    assert rules.topic("x/Less面试题.md")[0] == "前端"
    assert rules.topic("x/position属性详解.md")[0] == "前端"
    assert rules.topic("x/JavaGuide面试突击版.md")[0] == "Java基础"
