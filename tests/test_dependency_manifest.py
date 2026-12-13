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


def _declared_resolvable(*, include_dev: bool) -> set[str]:
    """当前平台可解析的声明依赖（带环境标记且不成立的跳过）——评审 T75。"""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    specs = list(project["dependencies"])
    if include_dev:
        specs += list(project.get("optional-dependencies", {}).get("dev", []))
    out: set[str] = set()
    for s in specs:
        req = Requirement(s)
        if req.marker is not None and not req.marker.evaluate():
            continue
        out.add(re.sub(r"[-_.]+", "-", req.name).lower())
    return out


def _declared(*, include_dev: bool) -> set[str]:
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    specs = list(project["dependencies"])
    if include_dev:
        specs += list(project.get("optional-dependencies", {}).get("dev", []))
    return {re.sub(r"[-_.]+", "-", Requirement(s).name).lower() for s in specs}


def _scan_imports(root: Path) -> set[str]:
    mods = set()
    if not root.exists():
        return mods
    for py in root.rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods.add(node.module.split(".")[0])
    return mods


def _third_party(mods: set[str]) -> set[str]:
    raw = {m for m in mods
           if m not in sys.stdlib_module_names and m not in _LOCAL and m != "__future__"
           and m not in _OPTIONAL}
    return {re.sub(r"[-_.]+", "-", _IMPORT_ALIASES.get(m, m)).lower() for m in raw}


def test_package_imports_are_runtime_declared():
    """`mianjing_kb/` 的 import 必须是运行期依赖（不是 dev-only）。"""
    need = _third_party(_scan_imports(REPO / "mianjing_kb"))
    declared = _declared(include_dev=False)
    assert need <= declared, f"包内 import 未在 pyproject 运行期依赖中声明: {sorted(need - declared)}"


def test_script_imports_are_declared():
    """`scripts/` 是维护脚本，允许依赖 dev extras（如 openpyxl）——评审 M21 之前这里没被扫。"""
    need = _third_party(_scan_imports(REPO / "scripts"))
    declared = _declared(include_dev=True)
    assert need <= declared, f"scripts 的 import 未在任何依赖清单里声明: {sorted(need - declared)}"


def test_lock_covers_all_declared_dependencies():
    """requirements.lock.txt 必须钉住每个直接依赖的已装版本；改依赖后要重新生成。"""
    lock_text = (REPO / "requirements.lock.txt").read_text(encoding="utf-8")
    pinned: dict[str, str] = {}
    for line in lock_text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        # 评审 T75：允许 `; marker` 后缀（平台专属包必须带，否则非 Windows 装不上）
        assert re.fullmatch(r"[A-Za-z0-9_.\-]+==[^\s;]+(?:;\s*.+)?", line),             f"lock 行不是精确钉版: {line}"
        name, ver = line.split("==", 1)
        ver = ver.split(";", 1)[0].strip()
        key = re.sub(r"[-_.]+", "-", name).lower()
        assert key not in pinned, f"lock 中重复: {name}"
        pinned[key] = ver
    # 评审 T75：只要求覆盖"当前平台可解析"的声明依赖——带环境标记且在本平台不成立的
    # （非 Windows 上的 pywin32）生成时会被跳过，不该算缺。
    missing = sorted(_declared_resolvable(include_dev=True) - set(pinned))
    assert not missing, f"lock 未覆盖当前平台可解析的声明依赖: {missing}"


def test_lock_versions_satisfy_declared_specifiers(tmp_path):
    """lock 里的版本要能落进 pyproject 的版本约束（防止手改 lock 造成假绿）。"""
    lock_text = (REPO / "requirements.lock.txt").read_text(encoding="utf-8")
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    specs = list(project["dependencies"]) + list(
        project.get("optional-dependencies", {}).get("dev", []))
    locked = {}
    for line in lock_text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line and "==" in line:
            name, ver = line.split("==", 1)
            locked[re.sub(r"[-_.]+", "-", name).lower()] = ver.split(";", 1)[0].strip()
    for spec in specs:
        req = Requirement(spec)
        if req.marker is not None and not req.marker.evaluate():
            continue                      # 评审 T75：本平台不成立的声明不在 lock 里
        key = re.sub(r"[-_.]+", "-", req.name).lower()
        assert key in locked, f"lock 缺 {req.name}"
        assert req.specifier.contains(locked[key]), f"{req.name}=={locked[key]} 不满足 {req.specifier}"


# ---------- 评审 T75 回归 ----------

def test_lock_lines_are_parsable_and_platform_packages_carry_markers():
    """T75：每行都能当 Requirement 解析；平台专属包必须带环境标记。

    修复前 lock 行是裸 `name==version`，`pip install -r requirements.lock.txt` 在 Linux 上会
    去装 pywin32 / win32-setctime 并失败；而既有测试的正则还显式禁止 `;marker`。
    """
    text = (REPO / "requirements.lock.txt").read_text(encoding="utf-8")
    lines = [ln.split("#", 1)[0].strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    for ln in lines:
        req = Requirement(ln)                     # 语法必须合法
        assert req.specifier, f"lock 行缺精确版本: {ln}"
    for name in ("pywin32", "win32-setctime"):
        hit = [ln for ln in lines if ln.lower().startswith(name + "==")]
        assert hit, f"lock 缺 {name}"
        assert all(";" in ln and "win32" in ln for ln in hit), f"{name} 缺平台标记: {hit}"
