# -*- coding: utf-8 -*-
"""R6-38：kb/config 路径校验——显式设置的环境变量必须有效（fail-fast），
未设置时保留占位默认（既有行为，工具按文档报"路径不存在"）。"""
import importlib
import os

import pytest


def _reload():
    from mianjing_kb.kb import config
    importlib.reload(config)
    return config


def test_explicit_placeholder_or_relative_root_fails_fast(monkeypatch):
    for k in ("KB_BUILD_DIR", "KB_DB"):
        monkeypatch.delenv(k, raising=False)
    saved = os.environ.get("KB_CORPUS_ROOT")
    try:
        for bad in ("<CORPUS_ROOT>", "corpus", "."):
            monkeypatch.setenv("KB_CORPUS_ROOT", bad)
            with pytest.raises(RuntimeError):
                _reload()
    finally:
        if saved is None:
            monkeypatch.delenv("KB_CORPUS_ROOT", raising=False)
        else:
            monkeypatch.setenv("KB_CORPUS_ROOT", saved)
    cfg = _reload()                          # 恢复后的模块必须立即可用
    assert cfg.CORPUS_ROOT is not None


def test_connect_rejects_placeholder_db_path():
    """2026-12-10 评审 C8：未设 KB_CORPUS_ROOT 时 DB_PATH 是相对占位路径，
    写库工具不得在 cwd 下 mkdir + 建空库 + 跑迁移后报"成功"。"""
    from mianjing_kb.kb import db as kbdb
    with pytest.raises(RuntimeError, match="占位符"):
        kbdb.connect("<CORPUS_ROOT>/21-面经数据库/build/kb.sqlite", create=True)
    with pytest.raises(RuntimeError, match="占位符"):
        kbdb.connect("<CORPUS_ROOT>/x/kb.sqlite", readonly=True)
