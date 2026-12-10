# -*- coding: utf-8 -*-
"""`kb/textio` 是 gate/extract/chunk_regress 共用的唯一解码顺序，必须有测试钉住。

顺序：utf-8-sig → gb18030 → utf-8（replace 兜底，并回传 "utf-8-replace" 让调用方知道
正文可能带替换符）。评审 M24：这个模块此前零测试，改坏了解码顺序全链路都不报警。
"""
from __future__ import annotations

from mianjing_kb.kb import textio


def test_plain_utf8(tmp_path):
    p = tmp_path / "a.md"
    p.write_bytes("中文正文 ABC".encode("utf-8"))
    text, enc = textio.read_text_info(p)
    assert text == "中文正文 ABC" and enc == "utf-8-sig"


def test_utf8_bom_is_stripped(tmp_path):
    p = tmp_path / "bom.md"
    p.write_bytes("\ufeff# 标题\n正文".encode("utf-8"))
    text, enc = textio.read_text_info(p)
    assert enc == "utf-8-sig"
    assert text.startswith("#") and "\ufeff" not in text   # BOM 不能留在正文里


def test_gb18030_fallback(tmp_path):
    p = tmp_path / "gbk.md"
    p.write_bytes("面试题：什么是 JVM".encode("gb18030"))
    text, enc = textio.read_text_info(p)
    assert enc == "gb18030" and text == "面试题：什么是 JVM"


def test_undecodable_falls_back_to_replace(tmp_path):
    p = tmp_path / "bad.md"
    p.write_bytes(b"\xff\xfe\x00\x81 broken")
    text, enc = textio.read_text_info(p)
    assert enc == "utf-8-replace"
    assert "\ufffd" in text and "broken" in text


def test_read_text_matches_read_text_info(tmp_path):
    p = tmp_path / "same.md"
    p.write_bytes("统一口径".encode("utf-8"))
    assert textio.read_text(p) == textio.read_text_info(p)[0]


def test_empty_file(tmp_path):
    p = tmp_path / "empty.md"
    p.write_bytes(b"")
    assert textio.read_text_info(p) == ("", "utf-8-sig")
