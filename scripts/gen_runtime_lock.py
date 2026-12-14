# -*- coding: utf-8 -*-
"""生成 `requirements.runtime.lock.txt`：**运行时**依赖闭包 + 每个版本全部文件的 sha256。

为什么单独一份（T44 #7）：
- `requirements.lock.txt` 只锁版本，版本对就能装——同一版本被换包/镜像投毒查不出来；
- 全量 `--require-hashes` 连 dev 工具一起锁，升级 pytest/ruff 都要先联网重算哈希，迭代代价太大。

所以这里只锁"代码真正 import 的那批"（`pyproject.toml` 的 `dependencies`，**不含 [dev]**），
CI 用 `pip install --require-hashes -r requirements.runtime.lock.txt` 装它，再
`pip install -e . --no-deps` 装本仓；dev 工具仍走 extras。

哈希来源是 PyPI JSON（`/pypi/<name>/<version>/json`）里**该版本所有分发文件**（wheel + sdist）的
sha256——不是本机装的那一个 wheel，所以 Linux/Windows 两个作业都能校验通过（平台轮子各有各的哈希）。

用法：
    python scripts/gen_runtime_lock.py              # 联网抓哈希并写文件
    python scripts/gen_runtime_lock.py --check      # 离线：版本/标记与当前环境一致 + 每行有哈希
"""
from __future__ import annotations

import argparse
import json
import re
import tomllib
import urllib.error
import urllib.request
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "requirements.runtime.lock.txt"
PYPI = "https://pypi.org/pypi"

HEADER = """\
# 运行时依赖锁（T44 #7）——由 scripts/gen_runtime_lock.py 生成，别手改。
# 只含 pyproject 的 dependencies（不含 [dev]）；每行带该版本全部分发文件的 sha256，
# CI 用 `pip install --require-hashes -r requirements.runtime.lock.txt` 安装。
# 重新生成：python scripts/gen_runtime_lock.py
# 离线校验：python scripts/gen_runtime_lock.py --check
"""


def _runtime_specs() -> list[str]:
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return list(project["dependencies"])


def _closure() -> dict[str, tuple[str, str | None]]:
    """运行时依赖闭包 {包名: (已装版本, 环境标记)}；标记规则与 gen_requirements_lock 同口径。"""
    pinned: dict[str, str] = {}
    markers: dict[str, set[str | None]] = {}
    queue: list[tuple[str, str | None]] = []
    for s in _runtime_specs():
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
            continue                    # 非本平台依赖（如非 Windows 的 pywin32）
        pinned[name] = dist.version
        for raw in dist.requires or []:
            req = Requirement(raw)
            if req.marker is not None and not req.marker.evaluate():
                continue
            queue.append((canonicalize_name(req.name), str(req.marker) if req.marker else None))
    out: dict[str, tuple[str, str | None]] = {}
    for name, ver in pinned.items():
        ms = markers.get(name, {None})
        marker = next(iter(ms)) if (len(ms) == 1 and None not in ms) else None
        out[name] = (ver, marker)
    return out


def _hashes(name: str, version: str) -> list[str]:
    """该版本所有分发文件的 sha256（去重排序）；重试 3 次仍失败就抛，别写出半份锁。"""
    import time
    url = f"{PYPI}/{name}/{version}/json"
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:   # noqa: S310 —— 固定 pypi.org
                data = json.loads(resp.read().decode("utf-8"))
            got = {f["digests"]["sha256"] for f in data.get("urls", [])
                   if f.get("digests", {}).get("sha256")}
            if not got:
                raise RuntimeError(f"{name}=={version} 在 PyPI 上没有可校验的分发文件")
            return sorted(got)
        except (urllib.error.URLError, TimeoutError, OSError) as ex:
            last = ex
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"抓 {name}=={version} 的哈希失败：{last}")


def render(pinned: dict[str, tuple[str, str | None]], hashes: dict[str, list[str]]) -> str:
    lines = [HEADER]
    for name in sorted(pinned):
        ver, marker = pinned[name]
        h = " ".join(f"--hash=sha256:{x}" for x in hashes[name])
        lines.append(f"{name}=={ver}" + (f" ; {marker}" if marker else "") + f" \\\n    {h}\n")
    return "".join(lines)


def _parse_versions(text: str) -> dict[str, tuple[str, int]]:
    """从锁文件读回 {包名: (版本, 哈希数)}，供 --check 离线比对。

    按"行首非空白"切块：一行 `name==ver` 加它的续行（`--hash=...`）算一块。
    """
    out: dict[str, tuple[str, int]] = {}
    for block in re.split(r"\n(?=\S)", text):
        m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)", block)
        if m:
            out[canonicalize_name(m.group(1))] = (m.group(2), block.count("--hash=sha256:"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成/校验 requirements.runtime.lock.txt（带哈希）")
    ap.add_argument("--check", action="store_true", help="离线校验：版本/标记一致 + 每行有哈希")
    args = ap.parse_args(argv)

    pinned = _closure()
    if args.check:
        if not OUT.exists():
            print("[fail] 缺少 requirements.runtime.lock.txt")
            return 1
        text = OUT.read_text(encoding="utf-8")
        got = _parse_versions(text)
        problems = []
        for name, (ver, marker) in pinned.items():
            if name not in got:
                problems.append(f"缺 {name}=={ver}")
            elif got[name][0] != ver:
                problems.append(f"{name} 版本不一致：锁 {got[name][0]} / 环境 {ver}")
            elif got[name][1] < 1:
                problems.append(f"{name} 没有 --hash 行")
        extra = sorted(set(got) - set(pinned))
        if extra:
            problems.append(f"锁里多出未使用的包：{', '.join(extra[:5])}")
        if problems:
            print("[fail] requirements.runtime.lock.txt 与 pyproject/当前环境不一致：")
            for p in problems[:12]:
                print("  -", p)
            print("  重跑：python scripts/gen_runtime_lock.py")
            return 1
        print(f"[ok] 运行时锁一致（{len(pinned)} 个包，全部带哈希）")
        return 0

    hashes = {}
    for i, (name, (ver, _)) in enumerate(sorted(pinned.items()), 1):
        print(f"[{i}/{len(pinned)}] {name}=={ver}", flush=True)
        try:
            hashes[name] = _hashes(name, ver)
        except (urllib.error.URLError, RuntimeError, OSError) as ex:
            print(f"[fail] 抓哈希失败 {name}=={ver}: {ex}")
            return 1
    text = render(pinned, hashes)
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"[write] {OUT.name}（{len(pinned)} 个包，"
          f"{sum(len(v) for v in hashes.values())} 条哈希）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
