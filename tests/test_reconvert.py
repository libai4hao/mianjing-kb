# -*- coding: utf-8 -*-
"""reconvert 回归（评审 T62）：源件缺失必须用统计侧的字面量，否则 skip_n 恒 0。"""
def test_missing_source_uses_skip_literal(tmp_path, monkeypatch):
    """T62：源件已删时 err 必须是「源件不存在（已删/隔离）」。

    修复前产出的是「源路径不安全或不存在: …」，与统计侧字面量永不相等 →
    skipped_src_gone 恒 0、源件缺失被算成 failed、退出码 1。
    """
    from mianjing_kb import reconvert as rc
    from mianjing_kb.kb import config

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    out = rc.convert_one_entry("src/gone.pdf", "题库", "Java", dry_run=True)
    assert out["ok"] is False
    assert out["err"] == "源件不存在（已删/隔离）"


def test_unsafe_path_is_not_counted_as_missing(tmp_path, monkeypatch):
    """T62 护栏：路径越界不是"源件没了"，不能被算成跳过。"""
    from mianjing_kb import reconvert as rc
    from mianjing_kb.kb import config

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    out = rc.convert_one_entry("../escape.pdf", "题库", "Java", dry_run=True)
    assert out["ok"] is False and "不安全" in out["err"]
