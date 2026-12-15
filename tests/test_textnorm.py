"""检索文本归一（部首 / 兼容汉字）的单元测试。

2026-12-15 评审 P0：首版只做逐字符 NFKC，refresh 后实测 CJK 部首补充块（U+2E80–U+2EFF）
因为没有兼容分解而**完全没被归一**（残留 4,409 字符 / 24 码位）。这里把两条通道都钉住，
并钉住"歧义码位故意不映射"的保守原则——映射错等于改坏原文。
"""
import unicodedata

from mianjing_kb.kb.textnorm import _RADICAL_MAP, has_radical, normalize_search_text


def test_kangxi_radical_and_compat_ideograph_fold_via_nfkc():
    # 康熙部首 ⼀（U+2F00）→ 一；CJK 兼容汉字 豈（U+F900）→ 豈 的规范字
    assert normalize_search_text("说\u2f00下 GET 和 POST 的区别") == "说一下 GET 和 POST 的区别"
    assert normalize_search_text("\uf900") == unicodedata.normalize("NFKC", "\uf900")


def test_supplement_radicals_fold_via_explicit_table():
    # CJK 部首补充块没有 NFKC 分解，必须走显式表（refresh 后实测残留的就是这一批）
    assert unicodedata.normalize("NFKC", "\u2eb4") == "\u2eb4"   # 前提：NFKC 无效
    assert normalize_search_text("在\u2eb4络7层协议中") == "在网络7层协议中"
    assert normalize_search_text("\u2eda面") == "页面"
    assert normalize_search_text("\u2ed3度") == "长度"
    assert normalize_search_text("\u2ec5\u2ec9\u2ed4") == "见贝门"
    assert normalize_search_text("\u2edd堂") == "食堂"


def test_ambiguous_radical_resolved_by_corpus_evidence():
    """⺩（Unicode 名 JADE→玉）字形与"王"重合；线上 9/9 处都是扑克牌的"小王/大王"，故映射为王。"""
    assert _RADICAL_MAP["\u2ea9"] == "\u738b"
    assert normalize_search_text("小\u2ea91张，大\u2ea91张") == "小王1张，大王1张"
    assert not has_radical("小王1张")


def test_ocr_misread_radical_is_deliberately_kept():
    """⺓（Unicode 名 THREAD→糸）在语料里是"什⺓帽子"的 OCR 误识，不是部首变体——不映射。"""
    assert "\u2e93" not in _RADICAL_MAP
    assert normalize_search_text("什\u2e93帽子") == "什\u2e93帽子"
    assert has_radical("什\u2e93帽子")


def test_normal_text_and_punctuation_untouched():
    """不做全量 NFKC：中文全角标点必须原样保留。"""
    src = "什么是 JVM？（内存区域），答：堆、栈、方法区。"
    assert normalize_search_text(src) == src
    assert not has_radical(src)


def test_none_and_empty():
    assert normalize_search_text(None) is None
    assert normalize_search_text("") == ""


def test_table_targets_are_single_cjk_ideographs():
    """映射表里不能出现"一对多"或非汉字目标——写错一个码位就是静默改数据。"""
    for src, dst in _RADICAL_MAP.items():
        assert len(dst) == 1, (src, dst)
        assert 0x4E00 <= ord(dst) <= 0x9FFF or 0x3400 <= ord(dst) <= 0x4DBF, (src, dst)
        assert 0x2E80 <= ord(src) <= 0x2EFF, src
