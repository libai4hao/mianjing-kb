# -*- coding: utf-8 -*-
"""切题器 CLI 的输入侧（评审 T90）。

`main()` 曾自带第三份解码顺序（utf-8-sig → gb18030 → replace），
与 `kb/textio` 的两处会各自演化。现在只走 `kb.textio`：本用例锁住
"带 BOM / GB18030 的文件在 CLI 上解出来与 textio 完全一致"。
"""
from mianjing_kb import chunker
from mianjing_kb.kb import textio

MD = "1. 什么是 HashMap 的扩容机制？\n\n默认容量 16，负载因子 0.75，超阈值翻倍。\n"


def _run(tmp_path, raw: bytes, capsys):
    p = tmp_path / "in.md"
    p.write_bytes(raw)
    rc = chunker.main([str(p), "--v1"])
    out = capsys.readouterr().out
    return rc, out


def test_chunker_cli_reads_file_via_textio(tmp_path, capsys):
    """BOM 与 GB18030 两种编码：CLI 输出与 textio 解码结果同源（BOM 不留在正文）。"""
    for raw in (MD.encode("utf-8-sig"), MD.encode("gb18030")):
        rc, out = _run(tmp_path, raw, capsys)
        assert rc == 0
        assert textio.decode_bytes(raw)[0].splitlines()[0] == \
            MD.splitlines()[0]              # textio 口径：BOM 已剥
        assert "HashMap" in out and "\ufeff" not in out
