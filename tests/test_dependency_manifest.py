# -*- coding: utf-8 -*-
"""依赖清单一致性：requirements.txt 必须与 pyproject 的运行时依赖 + [dev] 严格等价。

回归背景：CI 装完 requirements.txt 后跑 pytest，`tests/test_xlsx_budget.py` 因缺
openpyxl 在收集阶段 ImportError——两个清单各自维护、没有交叉校验。现在
requirements.txt 是文档化的开发环境入口，pyproject 是 pip 装包的事实来源，
任一侧漏写/写错都会让本用例失败，而不是等 CI 跑到一半才暴露。
"""
import ast
import re
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

REPO = Path(__file__).resolve().parents[1]


def _key(spec):
    """归一化 (PEP503 名字, 版本约束, 环境标记)：大小写与 -/_/. 互换视为同名。"""
    req = Requirement(spec)
    name = re.sub(r"[-_.]+", "-", req.name).lower()
    marker = str(req.marker or "").replace('"', "'").replace(" ", "")
    return (name, str(req.specifier), marker)


def _from_requirements():
    text = (REPO / "requirements.txt").read_text(encoding="utf-8")
    specs = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-"):
            raise AssertionError(f"requirements.txt 不支持 pip 选项行（会静默漏项）: {line}")
        specs.append(_key(line))
    return sorted(specs)


def _from_pyproject():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    specs = list(project["dependencies"])
    specs += list(project.get("optional-dependencies", {}).get("dev", []))
    return sorted(_key(s) for s in specs)


def test_requirements_matches_pyproject():
    req, proj = _from_requirements(), _from_pyproject()
    missing = [x for x in proj if x not in req]
    extra = [x for x in req if x not in proj]
    assert not missing, f"requirements.txt 缺少 pyproject 声明的依赖: {missing}"
    assert not extra, f"requirements.txt 多出 pyproject 未声明的依赖: {extra}"


# ---------- 第六轮审查回归（候选 R6-11/R6-39） ----------

_IMPORT_ALIASES = {  # import 名 → 发行包名（PEP503 归一后）
    "yaml": "pyyaml",
    "win32com": "pywin32",
    "win32process": "pywin32",
    "pywintypes": "pywin32",
    "win32api": "pywin32",
    "sqlite_vec": "sqlite-vec",
    "fitz": "pymupdf",
}
_LOCAL = {"mianjing_kb", "kb"}
# 有意做成"缺了也能降级运行"的可选增强，不进必装清单
_OPTIONAL = {"psutil", "fcntl"}


def _runtime_imports():
    mods = set()
    for py in (REPO / "mianjing_kb").rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods.add(node.module.split(".")[0])
    return mods


def test_runtime_imports_are_declared():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = {re.sub(r"[-_.]+", "-", Requirement(s).name).lower()
                for s in project["dependencies"]}
    raw = {m for m in _runtime_imports()
           if m not in sys.stdlib_module_names and m not in _LOCAL and m != "__future__"
           and m not in _OPTIONAL}
    need = {re.sub(r"[-_.]+", "-", _IMPORT_ALIASES.get(m, m)).lower() for m in raw}
    assert need <= declared, f"运行时 import 未在 pyproject 依赖中声明: {sorted(need - declared)}"
