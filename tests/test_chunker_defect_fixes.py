"""三类缺陷修复的回归测试（2026-12-06 定位 → 修复）。

类1 选择题选项块丢失 + 退化零长 span：
  - 裸题号行 + 题干行不得对同一行登记两个 bound（span 曾退化为零长、答案为空）；
  - A/B/C/D 选项块不是"目录幽灵答案"，同题去重不得把带选项的那条丢掉；
  - 零长 span 的 item 不产题，只进 `degenerate_spans` 诊断字段。
类2 题干折行尾巴进答案：
  - v2 出口把"极短且被判为题干续段"的答案回接进题干（不改 chunk() 的 blocks 语义）。
类3 编号陈述行不成题：
  - 只做诊断透出（`unrecognized_numbered`），不得改变 items。
"""
from mianjing_kb import chunker

EXAM_MD = """33.
基于统计的分词方法为()
A 正向最大匹配法
B 逆向最大匹配法
C 最少切分
D 条件随机场

34.
圆内接三角形是锐角三角形概率是多少()
A 1/4
B 1/3
C 1/2
D 2/3
"""


# ---------------- 类1 ----------------

def test_bare_qnum_line_does_not_duplicate_bound():
    """裸题号行 + 题干行：只出一条题，span 非零长，选项整块在答案里。"""
    v2 = chunker.chunk_v2(EXAM_MD)
    items = v2["items"]
    assert len(items) == 2, [it["q"] for it in items]
    for it in items:
        assert it["span"][0] < it["span"][1], it
        assert "A " in it["a"] and "D " in it["a"], it["a"]
    assert v2["degenerate_spans"] == []


def test_option_block_is_not_toc_ghost():
    assert chunker._toc_ghost_answer(
        "A 正向最大匹配法\n\nB 逆向最大匹配法\n\nC 最少切分\n\nD 条件随机场") is False
    assert chunker._toc_ghost_answer("A Socket\n\nB Named pipe") is False
    assert chunker._toc_ghost_answer("A 冒泡 B 快排 C 归并 D 堆排") is False
    # 真目录幽灵答案不受影响
    assert chunker._toc_ghost_answer("运⾏时常量池\n直接内存") is True
    assert chunker._toc_ghost_answer("") is False


def test_option_line_regex_rejects_term_lines():
    """严格选项行判据：术语行（ArrayList/BIO/AQS/CMS）不是选项行。"""
    for s in ("ArrayList<String> a = new ArrayList<>();",
              "BIO,NIO,AIO 有什么区别?",
              "AQS 原理概览",
              "CMS收集器是一种年老代垃圾收集器"):
        assert chunker.RE_OPTION_LINE.match(s) is None, s
    for s in ("A Socket", "A.劳动者在社会劳动过程中形成的所有关系", "D 函数名称"):
        assert chunker.RE_OPTION_LINE.match(s) is not None, s


def test_dedup_keeps_option_item_and_records_drop():
    """同题干两条：一条退化空答案、一条带选项 → 保留带选项那条，丢弃进诊断字段。"""
    def fake_chunk(md_text, split_long=True):
        blocks = [
            {"qid": 1, "q_text": "以下哪个选项不是块级元素()", "a_text": "",
             "style": "题号", "source_span": [0, 10], "a_segs": []},
            {"qid": 1, "q_text": "以下哪个选项不是块级元素()",
             "a_text": "A div\nB span\nC p\nD a", "style": "题号",
             "source_span": [10, 40], "a_segs": [[10, 40]]},
        ]
        return {"blocks": blocks, "leftovers": [], "dropped_qnos": [],
                "head_drops": [], "unrecognized_numbered": []}

    orig = chunker.chunk
    chunker.chunk = fake_chunk
    try:
        v2 = chunker.chunk_v2("x" * 40)
    finally:
        chunker.chunk = orig
    assert len(v2["items"]) == 1
    assert "A div" in v2["items"][0]["a"]
    assert [d["why"] for d in v2["dedup_dropped"]] == ["空答案被替换"]


def test_dedup_records_shorter_new_answer_drop():
    """2026-12-10 评审 M1：两条都有实质答案、新答案是旧答案子串且不长于旧答案时，
    旧实现让新 item 静默消失（不进 items / dedup_dropped / coverage）；现在必须进诊断。"""
    def fake_chunk(md_text, split_long=True):
        blocks = [
            {"qid": 1, "q_text": "什么是 JVM？", "a_text": "JVM 是 Java 虚拟机，运行字节码",
             "style": "题号", "source_span": [0, 20], "a_segs": [[0, 20]]},
            {"qid": 1, "q_text": "什么是 JVM？", "a_text": "JVM 是 Java 虚拟机",
             "style": "题号", "source_span": [20, 40], "a_segs": [[20, 40]]},
        ]
        return {"blocks": blocks, "leftovers": [], "dropped_qnos": [],
                "head_drops": [], "unrecognized_numbered": []}

    orig = chunker.chunk
    chunker.chunk = fake_chunk
    try:
        v2 = chunker.chunk_v2("x" * 40)
    finally:
        chunker.chunk = orig
    assert len(v2["items"]) == 1
    assert "运行字节码" in v2["items"][0]["a"]          # 保留更长的旧答案
    assert [d["why"] for d in v2["dedup_dropped"]] == ["新答案不长于旧答案，保留旧答案"]


def test_degenerate_span_item_is_not_emitted():
    """零长 span 的 item 不产题，只进诊断字段（重复 bound 的残留兜底）。"""
    def fake_chunk(md_text, split_long=True):
        blocks = [
            {"qid": 1, "q_text": "如何动态修改线程池参数?", "a_text": "",
             "style": "题号", "source_span": [7, 7], "a_segs": []},
            {"qid": 2, "q_text": "如何保证消息的消费顺序?", "a_text": "答：按队列分区",
             "style": "题号", "source_span": [7, 30], "a_segs": [[7, 30]]},
        ]
        return {"blocks": blocks, "leftovers": [], "dropped_qnos": [],
                "head_drops": [], "unrecognized_numbered": []}

    orig = chunker.chunk
    chunker.chunk = fake_chunk
    try:
        v2 = chunker.chunk_v2("x" * 30)
    finally:
        chunker.chunk = orig
    assert [it["q"] for it in v2["items"]] == ["如何保证消息的消费顺序?"]
    assert len(v2["degenerate_spans"]) == 1
    assert "零长span不产题" in v2["note"]


# ---------------- 类2 ----------------

def test_fold_tail_is_rejoined_to_stem_at_v2_exit():
    """答案极短且被判为悬空题干续段 → 回接进题干，span 不变。"""
    def fake_chunk(md_text, split_long=True):
        return {"blocks": [{"qid": 1, "q_text": "说说 Redis 和 MySQL 的",
                            "a_text": "区别", "style": "题号",
                            "source_span": [0, 20], "a_segs": [[0, 20]]}],
                "leftovers": [], "dropped_qnos": [], "head_drops": [],
                "unrecognized_numbered": []}

    orig = chunker.chunk
    chunker.chunk = fake_chunk
    try:
        v2 = chunker.chunk_v2("说说 Redis 和 MySQL 的\n区别\n")
    finally:
        chunker.chunk = orig
    it = v2["items"][0]
    assert it["q"] == "说说 Redis 和 MySQL 的区别"
    assert it["a"] == ""
    assert it["span"] == [0, 20]


def test_real_answer_is_not_rejoined():
    """有实质内容的答案不动（长度 > 25 或不是续段）。"""
    def fake_chunk(md_text, split_long=True):
        return {"blocks": [{"qid": 1, "q_text": "说说 Redis 和 MySQL 的",
                            "a_text": "Redis 是内存数据库，MySQL 是关系型数据库，"
                                      "两者在持久化与事务上有明显差异。",
                            "style": "题号", "source_span": [0, 60],
                            "a_segs": [[0, 60]]}],
                "leftovers": [], "dropped_qnos": [], "head_drops": [],
                "unrecognized_numbered": []}

    orig = chunker.chunk
    chunker.chunk = fake_chunk
    try:
        v2 = chunker.chunk_v2("x" * 60)
    finally:
        chunker.chunk = orig
    assert v2["items"][0]["q"] == "说说 Redis 和 MySQL 的"
    assert v2["items"][0]["a"].startswith("Redis 是内存数据库")


# ---------------- 类3（只诊断） ----------------

def test_unrecognized_numbered_is_diagnostic_only():
    """编号陈述行不成题：只计数，items 不受影响。"""
    md = ("## 1、因为 DR 模式是通过 MAC 地址改写机制实现转发，"
          "所以对上层透明。\n"
          "LVS 的三种模式里 DR 模式性能最好。\n"
          "## 2、什么是 Keepalived 的脑裂问题？\n"
          "两台主备同时持有 VIP。\n")
    v2 = chunker.chunk_v2(md)
    assert set(v2["unrecognized_numbered"]) == {"lines", "chars"}
    assert v2["unrecognized_numbered"]["lines"] >= 1
    assert "编号行未成题" in v2["note"]
    assert all(it["span"][0] < it["span"][1] for it in v2["items"])


# ---------------- 类4（同题去重顺序，评审 T90） ----------------

def test_dedup_three_same_key_keeps_original_position():
    """同一题干 ≥3 条、中间夹别的题时，替换必须留在原位（不搬移、不追加到末尾）。

    切片报告曾怀疑"同题去重 ≥3 条时 items 乱序"。实现走的是
    `items_after[dedup_pos[key]] = it` 保位替换，理论上不改顺序——这条用例把
    假设钉死：连着三次命中同一个 key（空答案替换 → 短答案被长答案替换），
    中间那条异键题的位置必须不变。
    """
    q, q2 = "什么是垃圾回收？", "什么是线程池？"
    a_short = "回收不可达对象，先标记再清除。"
    a_long = ("回收不可达对象，先标记再清除。分代收集并在存活对象复制移动时压缩内存，"
              "避免堆碎片化")
    md = "x" * 200          # 题干不必在原文里（既有去重用例同样只喂 fake block）
    spans = [(0, 10), (10, 20), (20, 30), (30, 40)]

    def blk(qid, qtext, atext, span):
        return {"qid": qid, "q_text": qtext, "a_text": atext, "style": "题号",
                "source_span": list(span), "a_segs": [list(span)] if atext else []}

    def fake_chunk(md_text, split_long=True):
        return {"blocks": [
            blk(1, q, "", spans[0]),
            blk(2, q2, "线程池复用线程并限制并发度", spans[1]),
            blk(3, q, a_short, spans[2]),
            blk(4, q, a_long, spans[3]),
        ], "leftovers": [], "dropped_qnos": [], "head_drops": [],
            "unrecognized_numbered": []}

    orig = chunker.chunk
    chunker.chunk = fake_chunk
    try:
        v2 = chunker.chunk_v2(md)
    finally:
        chunker.chunk = orig

    items = v2["items"]
    assert len(items) == 2, [it["q"] for it in items]
    # 位置 0 仍是垃圾回收（被替换成更长的答案），位置 1 是线程池——顺序未被搬移
    assert items[0]["q"] == q and "分代收集" in items[0]["a"]
    assert items[1]["q"] == q2
    assert [d["why"] for d in v2["dedup_dropped"]] == [
        "空答案被替换", "短答案被长答案替换"]
