# -*- coding: utf-8 -*-
"""一致性核对脚本自身的守卫：路径不能写死、docs-only 必须真的通过。"""
import re
from pathlib import Path

from mianjing_kb import consistency_check as cc


def test_repo_root_is_resolved_not_hardcoded():
    """公开仓库不许写本机绝对路径：交给 `Path(__file__).parents[1]`。"""
    assert (cc.REPO / "mianjing_kb" / "batch_label.py").is_file()
    src = Path(cc.__file__).read_text(encoding="utf-8")
    assert not re.search(r"[A-Za-z]:\\\\", src)
    assert "\\my-resource" not in src


def test_docs_only_passes_on_repo():
    """文档与代码常量当前一致；不一致时这里先红，而不是等发版前手核。"""
    res = cc.run(docs_only=True)
    assert res["bad"] == [], res["bad"]
    assert len(res["ok"]) >= 10


def test_main_exit_code_docs_only(capsys):
    assert cc.main(["--docs-only"]) == 0
    assert "通过" in capsys.readouterr().out
