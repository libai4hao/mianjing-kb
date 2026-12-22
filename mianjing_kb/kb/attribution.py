# -*- coding: utf-8 -*-
"""人工背书 / 写库主体的可归因性校验（2026-12-22 第三批）。

背景（评审 P2-13）：`batch_label --annotator` 默认是字面量 `"human"`、
`answer_backfill --accept` / `answer_review --apply` 的 `--confirmer` 缺省回落
`git config user.name`（再不行 `unattributed`）——一条脚本命令就能给金标或补答盖上
"人工已确认"的章，`G6b` 的确认覆盖率与 `answer_source=llm`（"人工复核通过"）的语义
随之虚高，库里永远看不出哪些行真有人背书。

口径：
- **背书/确认**（`human_confirmer` / `answer_confirmer`）：必须显式给出且可归因，
  占位值一律拒绝；
- **写库主体**（`annotator`，"谁把行写进库"）：必须显式给出；agent 产出的批次写
  `assistant-review` 是合法值（它如实记录"这批是 agent 写的"）。
"""
from __future__ import annotations

# 不可归因的占位值（大小写不敏感）。刻意包含历史默认值 `human` / `unattributed`
# 与 agent 身份 `assistant-review`——agent 不能当"人工背书"的主体。
NON_ATTRIBUTABLE = frozenset({
    "", "human", "assistant", "assistant-review", "agent", "bot", "unattributed",
    "unknown", "none", "null", "na", "n/a", "anonymous", "me", "人工", "未知", "未署名",
})


def require_confirmer(value: str | None, *, field: str = "confirmer") -> str:
    """人工**背书/确认**主体：必须显式给出且可归因（拒绝占位值）。不合规抛 ValueError。"""
    who = (value or "").strip()
    if not who:
        raise ValueError(f"{field} 为空：人工背书必须显式给出主体（不再有默认值或回落）")
    if who.lower() in NON_ATTRIBUTABLE:
        raise ValueError(
            f"{field}={who!r} 是不可归因的占位值：人工背书必须写具体的人"
            "（姓名 / 工号 / 邮箱），例如 '张三' 或 'li@corp'")
    return who


def require_annotator(value: str | None, *, field: str = "annotator") -> str:
    """**写库**主体（谁把行写进库）：必须显式给出；agent 批次可写 `assistant-review`。"""
    who = (value or "").strip()
    if not who:
        raise ValueError(f"{field} 为空：必须显式给出写库主体"
                         "（人工写姓名；agent 产出的批次写 assistant-review）")
    return who
