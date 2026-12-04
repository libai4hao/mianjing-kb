# -*- coding: utf-8 -*-
"""cluster 取题口径必须与生产链路（extract.text_of → chunk_v2）一致（B4-a）。

cluster 是 99 区删除闸门：它看到的题集若与 extract 落库的题集不是同一套切题口径，
删除判定就建立在另一套语义上。实测（2026-12-05）split_qa 口径在 399 件里只认出
1611 题、生产链路 4025 题，且答案块覆盖只有 5%——跨库答案覆盖判定基本失效。

注意本文件只能锁住 cluster↔extract 之间的漂移：两侧共用 chunk_v2，chunker 自身的
回归由 tests/test_chunker_stability_fixes.py 与 chunk_regress 门禁负责。
"""
from collections import defaultdict

from mianjing_kb import cluster as cl
from mianjing_kb import extract as ex


def _collect(tmp_path, body: str, monkeypatch, name="件.md"):
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    # 不 patch 的话 rel 退化成绝对路径，doc_stats 的键随 tmp_path 漂移
    monkeypatch.setattr(cl.config, "CORPUS_ROOT", tmp_path)
    cache = cl.TextCache(tmp_path / "cache.json", True)
    stats = defaultdict(int)
    items, doc_stats = cl.collect_questions([p], cache, stats)
    return p, items, doc_stats, stats


def _prod_rows(p):
    return ex._rows_from_text("d", ex.text_of(p))


MD_QLIST = (
    "# Java 后端面试题单（2026 春季校招版）\n\n"
    "1. JVM 内存模型\n"
    "2. 垃圾回收算法\n"
    "3. 类加载过程\n"
    "4. 线程池参数\n"
    "5. AQS 原理\n"
    "6. ThreadLocal 用途\n"
    "7. 分布式锁实现\n"
    "8. 索引失效场景\n"
)

MD_HEADING_QA = (
    "## 1. 什么是 JVM 内存模型？\n\n"
    "JVM 内存模型包括堆、栈、方法区与程序计数器，线程间靠 happens-before 规则保证可见性。\n\n"
    "## 2. 说说 GC 的分代收集？\n\n"
    "分代收集把堆分成新生代与老年代，新生代用复制算法，老年代用标记整理算法。\n"
)

MD_HIER_QLIST = (
    "4.1.1 String 类能被继承吗，为什么。\n"
    "4.1.2 StringBuilder 和 StringBuffer 有什么区别。\n"
    "4.1.3 说说 HashMap 的底层实现。\n"
    "4.1.4 ConcurrentHashMap 如何保证线程安全。\n"
    "4.1.5 说说 volatile 的作用。\n"
    "4.1.6 说说 synchronized 的原理。\n"
)

MD_NUMBERED_ANSWER_POINTS = (
    "1. 说说 Redis 集群方案？\n\n"
    "常见方案有下面几种：\n\n"
    "1. 主从复制\n从节点异步复制主节点的数据。\n\n"
    "2. Sentinel 哨兵\n体量较小时选用单主 Redis。\n\n"
    "3. Cluster 分片\n数据量上来后用 Cluster。\n\n"
    "2. 说说 Redis 持久化？\n\n"
    "RDB 与 AOF 两种，RDB 是快照，AOF 是追加写命令日志。\n"
)

# 同题重复、中间插一题：去重后留下 seq 更大的那条，排序口径必须跟生产一致
MD_DUP_WITH_OTHER = (
    "## 1. 什么是 JVM 内存模型？\n\n答：堆与栈。\n\n"
    "## 2. 说说 GC 的分代收集？\n\n答：新生代老年代。\n\n"
    "## 3. 什么是 JVM 内存模型？\n\n答：堆、栈、方法区、程序计数器与本地方法栈，"
    "线程间靠 happens-before 规则保证可见性与有序性。\n"
)

LONG_A1 = "堆内存用于存放对象实例，" * 2000        # 22000 字符 > A_TEXT_MAX
LONG_A2 = "栈内存存放局部变量，" * 2300            # 25300 字符 > A_TEXT_MAX
LONG_Q = "请详细说明" * 400                       # 2400 字符 > Q_TEXT_MAX


def _qa_body(pad: str = "") -> str:
    return ("1. 说说 JVM 内存模型？\n\n答：堆与栈和方法区" + pad + "。\n\n"
            "2. 说说 GC 分代收集？\n\n答：新生代与老年代" + pad + "。\n\n"
            "3. 说说 AQS 原理？\n\n答：队列同步器" + pad + "。\n")


def test_question_list_without_question_words_is_collected(tmp_path, monkeypatch):
    """题单里的编号行不带疑问词：split_qa 口径一条都认不出，删除闸门等于看不见这份件。"""
    _p, items, _ds, _st = _collect(tmp_path, MD_QLIST, monkeypatch)
    assert len(items) == 8, [it[1] for it in items]


def test_hierarchical_question_list_is_collected(tmp_path, monkeypatch):
    _p, items, _ds, _st = _collect(tmp_path, MD_HIER_QLIST, monkeypatch)
    assert len(items) == 6, [it[1] for it in items]


def test_answer_body_without_marker_is_kept(tmp_path, monkeypatch):
    """答案正文没有"答：/答案："标记时，split_qa 口径的答案块为空，跨库答案覆盖判定失效。"""
    _p, items, _ds, _st = _collect(tmp_path, MD_HEADING_QA, monkeypatch)
    assert len(items) == 2, [it[1] for it in items]
    assert all(it[3] for it in items), [it[3] for it in items]


def test_question_set_equals_production_question_set(tmp_path, monkeypatch):
    """题集必须与 extract 落库的题集逐条对齐（同序、同条数、同归一串）。"""
    for i, body in enumerate((MD_QLIST, MD_HEADING_QA, MD_HIER_QLIST,
                              MD_NUMBERED_ANSWER_POINTS, MD_DUP_WITH_OTHER)):
        p, items, _ds, _st = _collect(tmp_path, body, monkeypatch, name=f"件{i}.md")
        got = [it[0] for it in items]
        want = [r["q_norm"] for r in _prod_rows(p)]
        assert got == want, (body[:20], got, want)


def test_answer_set_equals_production_answer_set(tmp_path, monkeypatch):
    """答案集必须与落库逐条对齐；含空答案件（题单）两侧都应是空串。"""
    for i, body in enumerate((MD_HEADING_QA, MD_NUMBERED_ANSWER_POINTS, MD_QLIST)):
        p, items, _ds, _st = _collect(tmp_path, body, monkeypatch, name=f"件{i}.md")
        got = [it[3] for it in items]
        want = [cl.normalize(r["a_text"]) for r in _prod_rows(p)]
        assert got == want, (body[:20], got, want)


def test_duplicate_question_in_one_doc_is_deduped_like_production(tmp_path, monkeypatch):
    """同题重复出现：生产按 q_key 只留答案最长的一条，cluster 不得多算一条。"""
    body = (
        "## 1. 什么是 JVM 内存模型？\n\n"
        "JVM 内存模型包括堆、栈、方法区与程序计数器，线程间靠 happens-before 保证可见性。\n\n"
        "## 2. 什么是 JVM 内存模型？\n\n"
        "JVM 内存模型包括堆、栈、方法区、程序计数器与本地方法栈，"
        "线程间靠 happens-before 规则保证可见性与有序性，volatile 是其中一种实现手段。\n"
    )
    p, items, _ds, _st = _collect(tmp_path, body, monkeypatch)
    assert len(items) == 1, [it[1] for it in items]
    assert len(_prod_rows(p)) == 1


def test_order_matches_production_seq_order(tmp_path, monkeypatch):
    """去重后留下的那条 seq 更大，按 seq 排 → GC 在前。

    cluster 若按 dict 插入序输出（重复题沿用首次出现的位置），JVM 会排在 GC 前面，
    与落库顺序分叉；这会影响 LSH 候选遍历与强簇抽样的成员顺序。
    """
    p, items, _ds, _st = _collect(tmp_path, MD_DUP_WITH_OTHER, monkeypatch)
    rows = _prod_rows(p)
    assert [it[0] for it in items] == [r["q_norm"] for r in rows]
    assert items[0][0].startswith("说说gc"), [it[0] for it in items]


def test_answer_text_is_truncated_like_production(tmp_path, monkeypatch):
    """答案必须按 extract.A_TEXT_MAX 截断后再归一，否则跨库答案 Jaccard 与落库不同源。"""
    body = "## 1. 什么是 JVM 内存模型？\n\n答：" + LONG_A1 + "\n"
    p, items, _ds, _st = _collect(tmp_path, body, monkeypatch)
    rows = _prod_rows(p)
    assert len(rows) == 1 and len(items) == 1
    assert len(rows[0]["a_text"]) == ex.A_TEXT_MAX
    assert items[0][3] == cl.normalize(rows[0]["a_text"])


def test_dedup_tie_after_truncation_keeps_first_like_production(tmp_path, monkeypatch):
    """两条答案截断后等长 → 生产取先出现的那条（严格 > 才替换），cluster 必须一致。

    比未截断长度会留后面那条（更长），答案集与落库分叉。
    """
    body = ("## 1. 什么是 JVM 内存模型？\n\n答：" + LONG_A1 + "\n\n"
            "## 2. 什么是 JVM 内存模型？\n\n答：" + LONG_A2 + "\n")
    p, items, _ds, _st = _collect(tmp_path, body, monkeypatch)
    rows = _prod_rows(p)
    assert len(rows) == 1 and len(items) == 1
    assert len(rows[0]["a_text"]) == ex.A_TEXT_MAX
    assert items[0][3] == cl.normalize(rows[0]["a_text"])
    assert items[0][3].startswith("答堆内存"), items[0][3][:20]


def test_question_text_is_truncated_like_production(tmp_path, monkeypatch):
    """题干必须按 extract.Q_TEXT_MAX 截断；q_chars 是 text_coverage 的分子，不能抬高。"""
    body = "## 1. " + LONG_Q + "？\n\n答：堆与栈。\n"
    p, items, doc_stats, _st = _collect(tmp_path, body, monkeypatch)
    rows = _prod_rows(p)
    assert len(rows) == 1 and len(items) == 1
    assert len(rows[0]["q_text"]) == ex.Q_TEXT_MAX
    assert items[0][1] == rows[0]["q_text"]
    assert doc_stats["件.md"]["q_chars"] == len(rows[0]["q_text"])


def test_text_chars_is_production_visible_chars(tmp_path, monkeypatch):
    """覆盖率分母必须是生产链路看到的字符数。

    text_of 会做 NFKC、剥掉**非结构性** md 标题、保留 CRLF；直接 read_text 再正则剥
    所有标题会同时差在这三点上。
    """
    p, _items, doc_stats, _st = _collect(tmp_path, MD_HEADING_QA, monkeypatch)
    assert doc_stats["件.md"]["text_chars"] == len(ex.text_of(p))


def test_min_visible_chars_is_single_sourced(tmp_path, monkeypatch):
    """最小可见字符必须取 extract.MIN_CHARS 单源，旧口径硬编码 80 时这条会红。

    短件正文落在 [80, MIN_CHARS) 区间：旧阈值 80 会切出题，新阈值下 text_of 返回 ""。
    """
    short = _qa_body()
    assert 80 <= len(short.strip()) < ex.MIN_CHARS, len(short.strip())
    _p, items, doc_stats, stats = _collect(tmp_path, short, monkeypatch)
    assert items == []
    assert stats["docs"] == 1 and stats["error"] == 0
    assert doc_stats["件.md"]["n_q"] == 0

    padded = _qa_body("补充说明文字内容")
    assert len(padded.strip()) >= ex.MIN_CHARS
    _p2, items2, _ds2, _st2 = _collect(tmp_path, padded, monkeypatch, name="件2.md")
    assert len(items2) == 3, [it[1] for it in items2]
