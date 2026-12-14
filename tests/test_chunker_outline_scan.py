# -*- coding: utf-8 -*-
"""`_local_outline_mask` 的扫描代价与判据等价（评审 T90）。

原实现对每个"重复首现"各向前扫一遍找下一道题行，长文 + 高频重复题干时退化 O(n·m)。
改成"首现排序 + 只前进的游标"后，必须证明：
① 判据完全等价（用旧写法作参考实现逐个文档对拍）；
② 每行只判一次（用 `_match_question` 调用次数锁住，不用时间断言，避免抖动）。
"""

from mianjing_kb import chunker


def _ref_local_outline_key_scan(lines, blocked):
    """参考实现：旧写法「每个首现各前扫一遍」的 key 再现分支。

    只复刻被改动的那段循环（P2-2 的 run 分支没动，样本也刻意不触发它：
    要求 ≥8 条连续层级编号之间没有实质正文，下面的样本每两三条就被长正文打断）。
    """
    occurrences = {}
    for i, line in enumerate(lines):
        if i in blocked or not line.strip():
            continue
        if not (chunker.RE_NESTED_NUM.match(line) or chunker.RE_HIER_NUM.match(line)):
            continue
        q = chunker._match_question(line)
        if not q or not q[1].strip():
            continue
        key = chunker._QNORM_CLEAN.sub("", q[1].lower())
        if len(key) < 6:
            continue
        occurrences.setdefault(key, []).append(i)
    out = set()
    for indices in occurrences.values():
        if len(indices) < 2:
            continue
        for idx in indices[:-1]:
            next_q = idx + 1
            while next_q < len(lines) and not chunker._match_question(lines[next_q]):
                next_q += 1
            if next_q >= len(lines):
                continue
            intervening = [x.strip() for x in lines[idx + 1:next_q] if x.strip()]
            has_answer = any(
                chunker._qnorm_len(x) >= 18 and not chunker._is_section_title(x)
                for x in intervening)
            if not has_answer:
                out.add(idx)
    return out


FILLER = "这一段是正文：说明选主过程中任期递增、心跳超时与日志匹配的具体处理顺序。"

DOC_WITH_LOCAL_OUTLINE = [
    "# 分布式系统",
    "",
    "4.1.13 什么是 Raft 的选主过程",
    "",
    "4.1.14 如何保证分布式事务的最终一致性",
    "",
    FILLER,
    "",
    "4.1.13 什么是 Raft 的选主过程",
    "",
    FILLER + FILLER,
    "",
    "4.1.15 什么是两阶段提交的阻塞问题",
    "",
    "4.2.1 如何评估缓存穿透的概率",
    "",
    FILLER,
    "",
    "4.1.14 如何保证分布式事务的最终一致性",
    "",
    "4.1.15 什么是两阶段提交的阻塞问题",
    "",
    "4.2.1 如何评估缓存穿透的概率",
    "",
    FILLER,
]


def test_cursor_scan_matches_previous_rescan():
    """判据等价：游标版与旧逐次前扫版在含局部大纲的文档上给出同一组行号。"""
    lines = list(DOC_WITH_LOCAL_OUTLINE)
    blocked = set()
    got = chunker._local_outline_mask(lines, blocked)
    ref = _ref_local_outline_key_scan(lines, blocked)
    # 样本刻意不触发 run 分支，两者应完全相等
    assert got == ref
    assert ref, "样本必须真的命中局部大纲，否则对拍没有意义"


def test_cursor_scan_matches_previous_rescan_with_blocked_lines():
    """blocked（文首目录已判定的行）不参与时同样等价。"""
    lines = list(DOC_WITH_LOCAL_OUTLINE)
    blocked = {2, 8}
    assert chunker._local_outline_mask(lines, blocked) == \
        _ref_local_outline_key_scan(lines, blocked)


def test_match_question_runs_at_most_once_per_line(monkeypatch):
    """性能口径：`_match_question` 对**每一行**最多判一次（原实现最多判 4 遍）。

    构造重复题干密集的文档：key 段前扫、run 段的 hier_idx、run 段的 repro 都会碰到同一批行。
    只要按行号缓存，总调用次数就 ≤ 行数——这条断言同时锁住"不重复跑正则"和"不扫全文多遍"。
    """
    stem = "4.1.13 什么是 Raft 的选主过程"
    lines = []
    for _ in range(80):
        lines += [stem, "", FILLER, ""]
    assert len(lines) == 320

    calls = []
    real = chunker._match_question

    def counting(line):
        calls.append(line)
        return real(line)

    monkeypatch.setattr(chunker, "_match_question", counting)
    chunker._local_outline_mask(lines, set())

    # 320 行里每行最多判一次 → 总次数不超过行数（原实现这里会到 1000+）
    assert len(calls) <= len(lines), len(calls)
    assert len(calls) > 0


def test_query_cache_is_per_call_not_global(monkeypatch):
    """缓存必须是本次调用的局部量：`blocked` 变化后再算一遍，判据要跟着变。"""
    lines = list(DOC_WITH_LOCAL_OUTLINE)
    first = chunker._local_outline_mask(lines, set())
    second = chunker._local_outline_mask(lines, {2, 8})
    assert first != second            # 若缓存泄漏到模块级，第二次会直接复用第一次的结果
