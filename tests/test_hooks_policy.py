# -*- coding: utf-8 -*-
"""本地门禁脚本的口径回归（评审 M25）：钩子不许静默放行、ruff 目录要与 CI 一致。

这些是 shell/yaml 文件，Python 侧只能静态断言关键分支存在——但正好防住
"顺手把 exit 1 改回 exit 0"这类回归。
"""
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_pre_push_fails_closed_when_python_missing():
    hook = (REPO / "scripts" / "hooks" / "pre-push").read_text(encoding="utf-8")
    block = hook.split("if ! py=$(find_python); then", 1)
    assert len(block) == 2, "pre-push 应保留找不到解释器的分支"
    branch = block[1].split("\nfi\n", 1)[0]      # 内层 if 也是 "fi"，按行首匹配
    assert "KB_SKIP_PRIVACY_SCAN" in branch, "跳过门禁必须显式给环境变量"
    assert "exit 1" in branch, "找不到解释器时必须在显式跳过之外阻止推送"
    assert branch.index("exit 1") > branch.index("KB_SKIP_PRIVACY_SCAN")


def test_pre_commit_ruff_scope_matches_ci():
    cfg = (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "ruff check mianjing_kb tests scripts" in cfg
    assert "ruff check mianjing_kb tests scripts" in ci
