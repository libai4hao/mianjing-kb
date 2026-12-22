# -*- coding: utf-8 -*-
"""人工背书 / 写库主体的可归因性（2026-12-22 第三批）。

旧口径下 `--annotator` 默认是字面量 `"human"`、`--confirmer` 回落 `git config user.name`
（再不行 `unattributed`）——一条脚本命令就能给金标或补答盖上"人工已确认"的章。
"""
import pytest

from mianjing_kb.kb import attribution


def test_confirmer_must_be_explicit_and_attributable():
    assert attribution.require_confirmer("张三") == "张三"
    assert attribution.require_confirmer("  li@corp  ") == "li@corp"      # 去首尾空白
    for bad in ("", "   ", None):
        with pytest.raises(ValueError, match="为空"):
            attribution.require_confirmer(bad)


@pytest.mark.parametrize("placeholder", [
    "human", "Human", "assistant", "assistant-review", "agent", "bot",
    "unattributed", "unknown", "none", "null", "na", "n/a", "anonymous", "me",
    "人工", "未知", "未署名",
])
def test_confirmer_rejects_non_attributable_placeholders(placeholder):
    """占位值一律拒绝——agent 身份与"没留名"都不能当人工背书的主体。"""
    with pytest.raises(ValueError, match="不可归因"):
        attribution.require_confirmer(placeholder)


def test_annotator_requires_explicit_but_allows_agent_batches():
    """写库主体必须显式给出；agent 产出的批次写 assistant-review 是合法值。"""
    assert attribution.require_annotator("assistant-review") == "assistant-review"
    assert attribution.require_annotator("张三") == "张三"
    for bad in ("", "  ", None):
        with pytest.raises(ValueError, match="为空"):
            attribution.require_annotator(bad)
