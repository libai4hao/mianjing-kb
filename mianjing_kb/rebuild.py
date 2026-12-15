# -*- coding: utf-8 -*-
"""rebuild：切题器改动后的一条命令（2026-12-10 评审 S5）。

原来一次语料级重跑要手工串四步、每步各自记参数，漏一步就是"题换了但检索库没换"：

    改 chunker → chunk_regress --check → extract → canonical → refresh --reembed

本命令把它们串成有顺序、有前置检查、失败即停的链路：

  0. 前置检查：库里有"待落地 + 破坏性"迁移就不动手（先跑 rehearse_migrate，见 C3）；
  1. `chunk_regress --check`：切题器行为没对着基线就别往下写库；
  2. 热备份 `kb.sqlite`（SQLite backup API，走 `db.backup_db`，别用 copy2 漏 -wal）；
  3. `extract --doc-list`（不给清单就是全量重切）；
  4. `canonical`：题簇派生表重建（--no-canonical 可跳过）；
  5. `refresh --reembed`：影子重建 + G1–G5/G8/G10 门禁 + 原子切换（--copy-vec 可改拷贝向量）。

用法：
    python -m mianjing_kb.rebuild --check-only           # 只做前置检查 + chunk_regress，不写库
    python -m mianjing_kb.rebuild                        # 全量重切一条龙
    python -m mianjing_kb.rebuild --doc-list build/extract_blocked_doclist_20261210.txt
    python -m mianjing_kb.rebuild --copy-vec --no-canonical
    python -m mianjing_kb.rebuild --json

任何一步非 0 退出即停止，后续步骤不执行；返回 JSON 里有每步的退出码与输出尾巴。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.kb import config, db  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent


def _env(db_path: Path) -> dict:
    """子进程环境：库不是默认位置时把 KB_DB / KB_BUILD_DIR 一起对齐。"""
    env = dict(os.environ)
    if Path(db_path) != Path(config.DB_PATH):
        env["KB_DB"] = str(db_path)
        env["KB_BUILD_DIR"] = str(Path(db_path).parent)
    return env


def _run(args: list[str], env: dict, timeout: int | None = None) -> dict:
    proc = subprocess.run([sys.executable, *args], cwd=str(REPO), env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)
    return {"cmd": " ".join(args), "exit": proc.returncode,
            "stdout": proc.stdout.strip()[-4000:], "stderr": proc.stderr.strip()[-2000:]}


def pending_migrations(db_path: Path) -> list[str]:
    """只读打开库，列出代码里有、库里还没记的迁移版本（不打迁移）。"""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"数据库不存在：{path}")
    conn = sqlite3.connect(db.ro_uri(path), uri=True)
    try:
        has_sv = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
        ).fetchone() is not None
        applied = {r[0] for r in conn.execute("SELECT version FROM schema_version")} \
            if has_sv else set()
    finally:
        conn.close()
    return [v for v, _fn in db.MIGRATIONS if v not in applied]


def rebuild(db_path: Path, *, doc_list: str | None = None, chunk_check: bool = True,
            canonical: bool = True, copy_vec: bool = False,
            check_only: bool = False, timeout: int | None = None) -> dict:
    db_path = Path(db_path)
    env = _env(db_path)
    steps: list[dict] = []
    out = {"ok": False, "db": str(db_path), "doc_list": doc_list,
           "check_only": check_only, "steps": steps, "backup": None}

    def add(name: str, res: dict) -> bool:
        steps.append({"name": name, **res})
        return res["exit"] == 0

    # 0. 前置检查：待落地的破坏性迁移必须先人工复核（C3），否则 extract 写库会先被拦
    try:
        pending = pending_migrations(db_path)
    except FileNotFoundError as ex:
        out["why"] = str(ex)
        return out
    risky = [v for v in pending if v in db.DESTRUCTIVE_MIGRATIONS]
    out["pending_migrations"] = pending
    if risky:
        out["why"] = (f"待落地迁移含破坏性版本 {risky}：先跑 "
                      f"`python -m mianjing_kb.rehearse_migrate --db {db_path}` 复核，"
                      f"确认后设 {db.ALLOW_DESTRUCTIVE_ENV}=1 再执行本命令")
        return out

    # 1. 切题器回归：行为变了就停，别把差异写进库
    if chunk_check and not add("chunk_regress", _run(
            [str(TOOLS / "chunk_regress.py"), "--db", str(db_path), "--check", "--json"],
            env, timeout)):
        out["why"] = "chunk_regress --check 未通过：切题行为与基线不一致（改基线条目需 --make --force 并写评审记录）"
        return out

    if check_only:
        out["ok"] = True
        out["why"] = "check-only：未写库"
        return out

    # 2. 写库前热备份
    backup = db.backup_db(db_path)
    out["backup"] = str(backup)

    # 3. 抽题（清单给了就只重切这些文档）
    args = [str(TOOLS / "extract.py"), "--db", str(db_path)]
    if doc_list:
        args += ["--doc-list", doc_list]
    if not add("extract", _run(args, env, timeout)):
        out["why"] = "extract 失败：库内容可能已部分更新，用 backup 回滚后再查"
        return out

    # 4. 题簇重建
    if canonical and not add("canonical", _run(
            [str(TOOLS / "canonical.py"), "--db", str(db_path)], env, timeout)):
        out["why"] = "canonical 失败：派生表可能处于半重建状态，重跑 canonical 或回滚"
        return out

    # 5. 检索库重建 + 门禁 + 切换
    refresh_args = [str(TOOLS / "refresh.py"), "--copy-vec" if copy_vec else "--reembed"]
    if not add("refresh", _run(refresh_args, env, timeout)):
        out["why"] = "refresh 未通过：门禁失败未切换（线上库未动），看 steps.refresh 输出"
        return out

    out["ok"] = True
    return out


def _print_human(rep: dict) -> None:
    print(f"库：{rep['db']}")
    if rep.get("pending_migrations"):
        print(f"待落地迁移：{', '.join(rep['pending_migrations'])}")
    for st in rep["steps"]:
        flag = "ok  " if st["exit"] == 0 else "FAIL"
        print(f"[{flag}] {st['name']}")
        if st["exit"] != 0:
            tail = (st.get("stderr") or st.get("stdout") or "").strip().splitlines()[-6:]
            for line in tail:
                print(f"       {line}")
    if rep.get("backup"):
        print(f"备份：{rep['backup']}")
    print("结果：" + ("通过" if rep["ok"] else f"未完成 —— {rep.get('why', '')}"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="切题器改动后的一条命令：回归 → 备份 → 抽题 → 题簇 → refresh")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--doc-list", default=None, help="每行一个 doc_hash；不给就是全量重切")
    ap.add_argument("--no-chunk-check", action="store_true", help="跳过 chunk_regress --check")
    ap.add_argument("--no-canonical", action="store_true", help="跳过题簇重建")
    ap.add_argument("--copy-vec", action="store_true", help="refresh 拷向量而不是重嵌入")
    ap.add_argument("--check-only", action="store_true", help="只做前置检查与回归，不写库")
    ap.add_argument("--timeout", type=int, default=0, help="单步超时秒数（0=不限）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rep = rebuild(Path(args.db), doc_list=args.doc_list,
                  chunk_check=not args.no_chunk_check, canonical=not args.no_canonical,
                  copy_vec=args.copy_vec, check_only=args.check_only,
                  timeout=args.timeout or None)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        _print_human(rep)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
