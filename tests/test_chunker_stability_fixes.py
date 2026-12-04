# -*- coding: utf-8 -*-
"""切题稳定性与题型判定回归（第七轮审查 B2）。

每条都对应一个已复现的缺陷形态：先红后修，修复后转绿。
"""
from mianjing_kb import chunker


def _items(md: str):
    return chunker.chunk_v2(md)["items"]


def _stems(md: str):
    return [it["q"].strip() for it in _items(md)]


# ---- 未闭合围栏不得吞掉后续题目 ----

MD_UNCLOSED_FENCE = (
    "1. 什么是 JVM 内存模型？\n\n"
    "JVM 内存模型包括堆、栈、方法区。\n\n"
    "```java\n"
    "public class A {}\n\n"
    "2. 说说 volatile 的作用？\n\n"
    "volatile 保证可见性。\n\n"
    "3. 说说 synchronized 的原理？\n\n"
    "synchronized 基于 monitor。\n"
)


def test_unclosed_fence_keeps_following_questions():
    """只开不关的围栏曾把其后所有题并入上一题答案，且 coverage 报 1.0、probe 为空。"""
    r = chunker.chunk_v2(MD_UNCLOSED_FENCE)
    stems = [it["q"].strip() for it in r["items"]]
    assert len(stems) == 3, stems
    assert "volatile" in stems[1]
    assert "synchronized" in stems[2]


def test_unclosed_fence_code_line_is_not_a_question():
    """围栏打开后未闭合：代码行同样不得成题，且不得吞掉后面的题号行。"""
    md = (
        "1. 什么是 JVM？\n\n"
        "JVM 是虚拟机。\n\n"
        "```java\n"
        "public class A {}\n\n"
        "2. 说说 GC？\n\n"
        "GC 是垃圾回收。\n"
    )
    stems = _stems(md)
    assert len(stems) == 2, stems
    assert all("public class" not in s for s in stems)


# ---- 硬换行残句不是独立问句 ----

def test_hard_wrapped_fragment_is_not_a_question():
    """PDF 转出的 md 每行都是独立段落，prev_blank 恒为真；句号在疑问词之前的行
    是上一句的尾巴，不是独立问句（实测全量 43 条，全是答案正文）。"""
    md = (
        "1. -Xmx 设置多大合适？\n\n"
        "-Xmx：表示最大 Java 堆大小，建议设置为可用内存的最大值的\n\n"
        "80%。如何知道我的 JVM 能够使用最大值，使用 java -Xmx512M -version 命令来进行测试。\n\n"
        "2. 说说 GC？\n\n"
        "GC 是垃圾回收。\n"
    )
    stems = _stems(md)
    assert len(stems) == 2, stems
    assert all("80%" not in s for s in stems)


def test_numbered_question_with_full_stop_separator_is_kept():
    """`N。题干` 是真编号题，不能被残句守卫误杀。"""
    md = (
        "5。为什么主方法必须是静态的？\n\n"
        "因为 JVM 启动时不创建对象。\n\n"
        "8。在反射中用什么来表示参数表？\n\n"
        "用 Parameter 数组。\n"
    )
    stems = _stems(md)
    assert len(stems) == 2, stems
    assert "为什么主方法必须是静态的" in stems[0]
    assert "在反射中用什么来表示参数表" in stems[1]


def test_closed_fence_still_protects_code():
    """配对围栏内的代码仍不得成题。"""
    md = (
        "1. 什么是 JVM？\n\n"
        "```java\n"
        "2. 这行在代码块里，不是题\n"
        "```\n\n"
        "JVM 是虚拟机。\n"
    )
    assert _stems(md) == ["什么是 JVM？"]


# ---- 「面试官心理分析 / 面试题剖析」小节标题不是答案区边界 ----

MD_PSYCH_ANALYSIS = (
    "## 3、redis 都有哪些数据类型？分别在哪些场景下使用比较合适？\n\n"
    "### 面试官心理分析\n\n"
    "除非是面试官感觉看你简历，是工作 3 年以内的比较初级的同学。\n\n"
    "### 面试题剖析\n\n"
    "redis 主要有以下几种数据类型：\n\n"
    "string\n\n"
    "hash\n"
)


def test_answer_subsection_headings_do_not_truncate_answer():
    """`### 面试官心理分析` / `### 面试题剖析` 是答案内部小节，不是答案区边界。

    2026-12-05 三轮全量消融（1370 篇）证明把章节标题当硬边界会切掉真答案正文：
    无限制版 26 条答案变空；层级限定版 20 条；"答案区已有内容"版 0 变空但仍在
    85ceb5b7047bcac1 切掉 644/1768/546 字答案正文。收益（去掉跨章节 bleed）远小于
    代价，该方案已驳回，本条守住现状。
    """
    items = _items(MD_PSYCH_ANALYSIS)
    assert len(items) == 1, [it["q"] for it in items]
    assert "除非是面试官感觉看你简历" in items[0]["a"]
    assert "redis 主要有以下几种数据类型" in items[0]["a"]
    assert "hash" in items[0]["a"]


# ---- 编程题文档判定不得被混合标题误命中 ----

def test_mixed_title_with_coding_word_is_not_coding_doc():
    assert chunker._is_coding_doc(
        ["# Java 编程题与八股总结", "", "1. 说说 JVM", "", "2. 说说 GC"]) is False


def test_dedicated_coding_title_is_coding_doc():
    assert chunker._is_coding_doc(["# 华为2016校园招聘上机笔试题", "", "1. 题目描述"]) is True
    assert chunker._is_coding_doc(["# 剑指Offer", "", "1. 题目描述"]) is True


def test_coding_head_plus_sample_is_coding_doc():
    assert chunker._is_coding_doc(
        ["编程题", "", "示例1：", "", "输入描述：", "", "正文"]) is True


# ---- 稀疏选项行不得全局关闭编号陈述句闸 ----

def _sparse_option_doc() -> str:
    return (
        "## 1. 什么是阻塞队列？\n\n阻塞队列是接口。\n\n"
        + "".join("%d. 知识点%d：这是第%d条陈述句，内容足够长用于触发闸门。\n"
                  % (i, i, i) for i in (2, 3, 4))
        + "\n"
        + "".join("正文第%d段，这是一段普通的讲解文字，用于稀释选项行的密度。\n" % i
                  for i in range(200))
        + "".join("A、选项%d内容\n" % i for i in range(8))
    )


def test_sparse_option_lines_still_switch_exam_mode():
    """exam_mode 只按绝对计数（≥8 行选项），不加密度条件。

    2026-12-05 消融实测：改成"绝对计数 + 密度"会让 87e8e690/496d8f48/34cf2454/
    65c8c775 四篇长题库丢掉 182 道真题、并把答案片段提成题，净损失远大于收益。
    """
    stems = _stems(_sparse_option_doc())
    assert len(stems) > 1, stems
    assert any("知识点2" in s for s in stems), stems


def test_dense_exam_paper_still_treats_numbered_items_as_questions():
    """真试卷（选项行密集）仍按题处理。"""
    md = (
        "1. 下列关于 JVM 的说法正确的是（ ）\n"
        "A、堆是线程私有的\n"
        "B、栈是线程私有的\n"
        "C、方法区存放类信息\n"
        "D、程序计数器可能溢出\n\n"
        "2. 下列关于 GC 的说法正确的是（ ）\n"
        "A、标记清除会产生碎片\n"
        "B、复制算法不产生碎片\n"
        "C、标记整理会产生碎片\n"
        "D、分代收集只用于老年代\n\n"
        "3. 下列关于锁的说法正确的是（ ）\n"
        "A、偏向锁无需 CAS\n"
        "B、轻量级锁用 CAS\n"
        "C、重量级锁用 monitor\n"
        "D、读写锁不可重入\n\n"
        "4. 下列关于 volatile 的说法正确的是（ ）\n"
        "A、保证原子性\n"
        "B、保证可见性\n"
        "C、禁止重排序\n"
        "D、保证有序性\n"
    )
    stems = _stems(md)
    assert len(stems) >= 4, stems


# ---- 题型启发式不得把技术题判成 HR / 项目 ----

def test_technical_pros_cons_is_not_hr():
    assert chunker.classify_qtype("Redis 和 Memcached 的优缺点区别？") == "八股"
    assert chunker.classify_qtype("说说 ArrayList 的优缺点") == "八股"


def test_personal_pros_cons_is_still_hr():
    assert chunker.classify_qtype("你的优缺点是什么？") == "HR"
    assert chunker.classify_qtype("自我介绍") == "HR"
    assert chunker.classify_qtype("为什么选择我们公司？") == "HR"


def test_technical_question_mentioning_project_is_not_project():
    assert chunker.classify_qtype("Spring 项目中如何解决循环依赖？") == "八股"


def test_real_project_question_is_still_project():
    assert chunker.classify_qtype("介绍一下你负责的项目") == "项目"
    assert chunker.classify_qtype("简历上的项目难点") == "项目"


# ---- B6：题单 run 与答案里的编号列表必须能分开 ----

MD_HIER_QLIST = (
    "4.1.1 String 类能被继承吗，为什么。\n"
    "4.1.2 StringBuilder 和 StringBuffer 有什么区别。\n"
    "4.1.3 说说 HashMap 的底层实现。\n"
    "4.1.4 ConcurrentHashMap 如何保证线程安全。\n"
    "4.1.5 说说 volatile 的作用。\n"
    "4.1.6 说说 synchronized 的原理。\n"
)


def test_hier_numbered_question_list_yields_every_question():
    """层级编号题单整篇无答案、无空行分隔：曾被判成章节，整篇只切出第一题。"""
    stems = _stems(MD_HIER_QLIST)
    assert len(stems) == 6, stems
    assert "StringBuilder" in stems[1]


MD_FLAT_QLIST = (
    "1. JVM 内存模型\n"
    "2. 垃圾回收算法\n"
    "3. 类加载过程\n"
    "4. 线程池参数\n"
    "5. AQS 原理\n"
    "6. ThreadLocal 用途\n"
)


def test_flat_numbered_question_list_yields_every_question():
    """单级编号题单无空行分隔：后续行曾被吸进上一题答案，而 coverage 仍报满。

    题干刻意不带问词——带"说说"的行本来就能成题，测不出这条规则。
    """
    stems = _stems(MD_FLAT_QLIST)
    assert len(stems) == 6, stems
    assert "垃圾回收" in stems[1]


def test_numbered_answer_points_still_stay_in_parent_answer():
    """答案里的编号要点不是题单：题单闸门按整篇"几乎无答案正文"判定，这里不该放行。"""
    md = (
        "1. 说说 Redis 集群方案？\n\n"
        "常见方案有下面几种：\n\n"
        "1. 主从复制\n"
        "从节点异步复制主节点的数据。\n\n"
        "2. Sentinel 哨兵\n"
        "体量较小时选用单主 Redis。\n\n"
        "3. Cluster 分片\n"
        "数据量上来后用 Cluster。\n\n"
        "2. 说说 Redis 持久化？\n\n"
        "RDB 与 AOF 两种。\n\n"
        "3. 说说 Redis 过期策略？\n\n"
        "惰性删除加定期删除。\n\n"
        "4. 说说 Redis 淘汰策略？\n\n"
        "八种淘汰策略。\n\n"
        "5. 说说 Redis 事务？\n\n"
        "MULTI/EXEC。\n"
    )
    r = chunker.chunk_v2(md)
    stems = [it["q"].strip() for it in r["items"]]
    assert len(stems) == 5, stems
    assert "Sentinel" in (r["items"][0]["a"] or "")


def test_numbered_code_doc_does_not_become_question_list():
    """编号行以代码为主的文档（OCR 代码题）不启用题单模式。"""
    md = (
        "1. int add （int a ，int b）\n"
        "2. {\n"
        "3. int sum = a + b ;\n"
        "4. return sum ;\n"
        "5. }\n"
        "6. void swap （int * p ，int * q）\n"
        "7. {\n"
        "8. int tmp = * p ;\n"
    )
    stems = _stems(md)
    assert stems == [], stems


def test_glued_numbering_in_question_list_still_splits():
    """题干里粘连后续题号时仍按 R9 拆成多题，不能被题单分支整行吞掉。"""
    md = (
        "1. JVM 内存模型\n"
        "2. 垃圾回收算法\n"
        "3. 类加载过程\n"
        "4. 线程池参数\n"
        "5. AQS 原理\n"
        "6. ThreadLocal 用途7. volatile 的作用\n"
    )
    stems = _stems(md)
    assert len(stems) == 7, stems
    assert "volatile" in stems[-1]


def test_glued_hier_numbering_in_question_list_splits():
    """层级题干里紧贴粘连后续层级题号（编号前是汉字）也要拆开，S4 预拆分漏掉这一形态。"""
    md = (
        "4.1.1 String 类能被继承吗，为什么。\n"
        "4.1.2 StringBuilder 和 StringBuffer 有什么区别。\n"
        "4.1.3 说说 HashMap 的底层实现。\n"
        "4.1.4 ConcurrentHashMap 如何保证线程安全。\n"
        "4.1.5 说说 volatile 的作用4.1.6 说说 synchronized 的原理\n"
        "4.1.7 说说 AQS 的原理。\n"
    )
    stems = _stems(md)
    assert len(stems) == 7, stems
    assert "synchronized" in stems[5]


def test_answer_section_label_in_question_list_is_not_a_question():
    """题单文档里的 `## N. 知识点汇总` 仍是答案小节标签，不能提成题。"""
    md = (
        "1. JVM 内存模型\n"
        "2. 垃圾回收算法\n"
        "## 3. 知识点汇总\n"
        "4. 类加载过程\n"
        "5. 线程池参数\n"
        "6. AQS 原理\n"
    )
    stems = _stems(md)
    assert len(stems) == 5, stems
    assert all("知识点汇总" not in x for x in stems)


def test_numbered_answer_points_do_not_open_question_list_mode():
    """题 + 编号答案要点（题号在要点上重启）整篇不算题单，要点不能提成题。"""
    md = (
        "1. 说说 Redis 集群方案？\n"
        "1. 主从复制：从节点异步复制主节点的数据。\n"
        "2. Sentinel 哨兵：体量较小时选用单主 Redis。\n"
        "2. 说说 Redis 持久化？\n"
        "1. RDB：快照方式持久化到磁盘。\n"
        "2. AOF：追加写命令日志文件。\n"
        "3. 说说 Redis 过期策略？\n"
        "1. 惰性删除：访问时才检查是否过期。\n"
        "2. 定期删除：后台定时随机抽查过期键。\n"
        "4. 说说 Redis 淘汰策略？\n"
        "1. noeviction：内存满了直接报错。\n"
        "2. allkeys-lru：按最近最少使用淘汰。\n"
        "5. 说说 Redis 事务？\n"
        "1. MULTI：开启事务把命令放进队列。\n"
        "2. EXEC：按顺序执行队列里的命令。\n"
    )
    assert chunker._is_question_list_doc(md.splitlines()) is False
    stems = _stems(md)
    assert len(stems) == 5, stems


def test_question_list_doc_gate_accepts_bare_question_list():
    assert chunker._is_question_list_doc(MD_HIER_QLIST.splitlines()) is True
    assert chunker._is_question_list_doc(MD_FLAT_QLIST.splitlines()) is True


def test_question_list_doc_gate_rejects_doc_with_answers():
    """带答案正文的文档不进题单模式：整篇放行会把答案里的编号要点提成题。"""
    md = (
        "1. 说说 Redis 集群？\n"
        "主从复制加哨兵。\n"
        "2. 说说 Redis 持久化？\n"
        "RDB 与 AOF。\n"
        "3. 说说 Redis 过期策略？\n"
        "惰性删除加定期删除。\n"
        "4. 说说 Redis 淘汰策略？\n"
        "八种淘汰策略。\n"
        "5. 说说 Redis 事务？\n"
        "MULTI/EXEC。\n"
        "6. 说说 Redis 穿透？\n"
        "布隆过滤器。\n"
    )
    assert chunker._is_question_list_doc(md.splitlines()) is False


def test_question_list_doc_gate_rejects_numbered_code_doc():
    """编号行以代码为主的文档（OCR 代码题）不进题单模式。"""
    md = (
        "1. int add （int a ，int b）\n"
        "2. {\n"
        "3. int sum = a + b ;\n"
        "4. return sum ;\n"
        "5. }\n"
        "6. void swap （int * p ，int * q）\n"
        "7. {\n"
    )
    assert chunker._is_question_list_doc(md.splitlines()) is False


def test_question_list_doc_gate_needs_five_numbered_lines():
    """零星编号行不构成题单：短文档不启用新规则。"""
    assert chunker._is_question_list_doc(["1. 说说 JVM？", "2. 说说 GC？"]) is False


def test_answer_lead_in_counts_as_answer_prose():
    """“答案要点：”是答案正文；短标签（“JVM”“开源框架”）不是。"""
    assert chunker._is_answer_prose("答案要点：") is True
    assert chunker._is_answer_prose("答：") is True
    assert chunker._is_answer_prose("JVM") is False
    assert chunker._is_answer_prose("开源框架") is False
    assert chunker._is_answer_prose("---") is False
