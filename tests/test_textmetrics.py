# -*- coding: utf-8 -*-
"""文本质量门禁指标的单元测试：健康中文 vs 字体编码损坏的乱码。"""
from kb import textmetrics as tm

HEALTHY = ("Java 面试题：HashMap 的扩容机制？答：默认容量 16，负载因子 0.75，"
           "扩容时容量翻倍并重新分配桶；红黑树化阈值为 8，退化阈值为 6。"
           "并发场景下 ConcurrentHashMap 使用 CAS + synchronized 保证线程安全。")

# 取自真实语料里的坏字体提取结果
GARBLED = "5.2̵\nړ\u0af2ୗ᭗ᦔᶎᦶෆቘ ٣٤ ٽ ٿ"


def test_healthy_cjk_ratio():
    assert tm.cjk_ratio(HEALTHY) > 0.4
    assert tm.garbled_ratio(HEALTHY) == 0.0


def test_garbled_detected():
    assert tm.cjk_ratio(GARBLED) < 0.05
    assert tm.garbled_ratio(GARBLED) > 0.3
    assert tm.metrics(GARBLED)["visible_chars"] > 0


def test_verdict_thresholds():
    kw = dict(cjk_min=0.15, garbled_max=0.01, valid_min=0.90, min_visible=800)
    assert tm.verdict(HEALTHY, **kw) == "non_content"        # 字符量不足
    assert tm.verdict(GARBLED, **kw) == "garbled"
    long_healthy = HEALTHY * 30
    assert tm.verdict(long_healthy, **kw) == "pass"


def test_strip_markdown_noise():
    src = "# 标题\n![图](a.png)\n[链接](http://x)\n```java\nint a=1;\n```\n正文"
    out = tm.strip_markdown_noise(src)
    assert "a.png" not in out and "http://x" not in out
    assert "正文" in out


# ---------- 评审 T90：metrics() 单遍化后的口径对拍 ----------

def test_metrics_matches_single_purpose_helpers():
    """合并计算不得改变任何一项指标：与四个单项函数逐个对拍。

    metrics() 原来是 `visible_chars` + `cjk_count` + 三个 *_ratio 各算一遍（同一文本
    去空白 5 次、遍历 4 遍）。改成一次去空白、一遍统计后，分子分母必须仍与单项一致，
    否则门禁判定会在不知不觉中漂移。
    """
    samples = [HEALTHY, GARBLED, HEALTHY * 4, "", "   ", "\u3000\u3000",
               "pure ascii 123", "混合 English 与中文，标点！？", "替换符\ufffd与控制符\x07"]
    for s in samples:
        m = tm.metrics(s)
        assert m == {
            "visible_chars": tm.visible_chars(s),
            "cjk_chars": tm.cjk_count(s),
            "cjk_ratio": round(tm.cjk_ratio(s), 4),
            "garbled_ratio": round(tm.garbled_ratio(s), 4),
            "valid_ratio": round(tm.valid_ratio(s), 4),
        }, repr(s)


def test_metrics_touches_text_once(monkeypatch):
    """性能口径：metrics() 对同一文本只做一次去空白（锁住"不再五次遍历"）。"""
    calls = []

    class _CountingWS:
        def __init__(self, inner):
            self._inner = inner

        def sub(self, repl, s, *a, **kw):
            calls.append(len(s))
            return self._inner.sub(repl, s, *a, **kw)

    monkeypatch.setattr(tm, "_WS_RE", _CountingWS(tm._WS_RE))
    tm.metrics(HEALTHY * 3)
    assert len(calls) == 1


def test_verdict_unchanged_on_healthy_and_garbled():
    """合并计算后 verdict 的判定序列（乱码→CJK→内容量→有效率）不变。"""
    kw = dict(cjk_min=0.15, garbled_max=0.01, valid_min=0.90, min_visible=1)
    assert tm.verdict(HEALTHY, **kw) == "pass"
    assert tm.verdict(GARBLED, **kw) == "garbled"
