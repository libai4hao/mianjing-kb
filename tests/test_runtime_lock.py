# -*- coding: utf-8 -*-
"""T44 #7：运行时依赖锁必须覆盖 pyproject 的每个运行时依赖，且每行都带 sha256。

离线用例：不联网、不装包，只核对锁文件与 pyproject 的对应关系，
防止"改了依赖忘了重生成锁"导致 CI 用 `--require-hashes` 装到旧组合。
"""
import importlib.util
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[1]
LOCK = REPO / "requirements.runtime.lock.txt"


def _script():
    spec = importlib.util.spec_from_file_location(
        "_gen_runtime_lock", REPO / "scripts" / "gen_runtime_lock.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _project_deps() -> list[str]:
    return tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]


def test_lock_exists_and_every_line_has_hashes():
    gen = _script()
    assert LOCK.exists(), "缺少 requirements.runtime.lock.txt"
    parsed = gen._parse_versions(LOCK.read_text(encoding="utf-8"))
    assert parsed, "锁文件解析不出任何包"
    empty = [n for n, (_, h) in parsed.items() if h < 1]
    assert not empty, f"这些包没有 --hash：{empty[:5]}"


def test_lock_covers_every_direct_runtime_dependency():
    gen = _script()
    parsed = gen._parse_versions(LOCK.read_text(encoding="utf-8"))
    for spec in _project_deps():
        name = canonicalize_name(Requirement(spec).name)
        assert name in parsed, f"{name} 没进运行时锁（改了 pyproject 记得重跑生成脚本）"


def test_lock_has_no_dev_only_packages():
    """锁只含运行时闭包：[dev] 里的 pytest/ruff 不该出现（那是 extras 的事）。"""
    gen = _script()
    parsed = gen._parse_versions(LOCK.read_text(encoding="utf-8"))
    assert "pytest" not in parsed
    assert "ruff" not in parsed
