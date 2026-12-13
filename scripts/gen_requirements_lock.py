# -*- coding: utf-8 -*-
"""生成 `requirements.lock.txt`：把 pyproject 的直接依赖连同传递依赖钉到当前已装版本。

评审 M21：`requirements.txt` / `pyproject` 只有下界（`fastembed>=0.4` 这种），
同一天装两次可能得到不同版本，事故无法复现。本脚本算出依赖闭包再写精确版本。

用法（在已实测通过的虚拟环境里跑）：
    python scripts/gen_requirements_lock.py           # 写 requirements.lock.txt
    python scripts/gen_requirements_lock.py --check   # 只比对，漂了返回 1（CI 用）

不改依赖版本，只记录"这套代码验证过的组合"。
"""
from __future__ import annotations

import argparse
import tomllib
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "requirements.lock.txt"

HEADER = """\
# 依赖锁定（评审 M21）——由 scripts/gen_requirements_lock.py 生成，别手改。
# 记录"这套代码实测跑通时的完整依赖组合"：直接依赖来自 pyproject.toml（含 [dev]），
# 其余是按 Requires-Dist 展开的传递依赖，版本取生成时的已装版本。
# 重新生成：python scripts/gen_requirements_lock.py
# 只校验不写：python scripts/gen_requirements_lock.py --check
"""


def _direct_specs() -> list[str]:
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    specs = list(project["dependencies"])
    specs += list(project.get("optional-dependencies", {}).get("dev", []))
    return specs


def _closure() -> dict[str, tuple[str, str | None]]:
    """返回 {包名: (已装版本, 环境标记)}。

    评审 T75：标记只在"所有引入路径都带同一个标记"时保留——包若在任一路径下被无条件需要，
    就不能写成有条件，否则在别的平台上会漏装。标记文本按 packaging 归一（`sys_platform == "win32"`）。
    """
    pinned: dict[str, str] = {}
    markers: dict[str, set[str | None]] = {}
    queue: list[tuple[str, str | None]] = []
    for s in _direct_specs():
        req = Requirement(s)
        queue.append((canonicalize_name(req.name), str(req.marker) if req.marker else None))
    while queue:
        name, marker = queue.pop()
        markers.setdefault(name, set()).add(marker)
        if name in pinned:
            continue
        try:
            dist = distribution(name)
        except PackageNotFoundError:
            continue                      # 非本平台依赖（如非 Windows 的 pywin32）
        pinned[name] = dist.version
        for raw in dist.requires or []:
            req = Requirement(raw)
            if req.marker is not None and not req.marker.evaluate():
                continue                  # extra / 平台 / 版本条件不成立
            queue.append((canonicalize_name(req.name), str(req.marker) if req.marker else None))
    out: dict[str, tuple[str, str | None]] = {}
    for name, ver in pinned.items():
        ms = markers.get(name, {None})
        marker = next(iter(ms)) if (len(ms) == 1 and None not in ms) else None
        out[name] = (ver, marker)
    return out


def render(pinned: dict[str, tuple[str, str | None]]) -> str:
    lines = [HEADER]
    for name in sorted(pinned):
        ver, marker = pinned[name]
        # 评审 T75：平台专属包必须带标记，否则 `pip install -r requirements.lock.txt`
        # 在非 Windows 上会去装 pywin32 / win32-setctime 并失败。
        lines.append(f"{name}=={ver}" + (f"; {marker}" if marker else "") + "\n")
    return "".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成/校验 requirements.lock.txt")
    ap.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = ap.parse_args(argv)

    text = render(_closure())
    if args.check:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current.rstrip() == text.rstrip():
            print("[ok] requirements.lock.txt 与当前环境一致")
            return 0
        print("[fail] requirements.lock.txt 已过期，重跑 scripts/gen_requirements_lock.py")
        return 1
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"[write] {OUT.name}（{text.count('==')} 个包）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
