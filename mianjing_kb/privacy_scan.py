# -*- coding: utf-8 -*-
"""privacy_scan：提交前扫描仓库里的个人信息 / 本机路径 / 密钥残留。

扫描对象是 **git 已跟踪文件**（默认）或 **暂存区**（--staged，供 pre-commit 调用），
不扫未跟踪文件——工作区的临时产物不该挡住提交。
`--staged` 读的是 index 里的 blob（`git show :path`），不是工作区当前内容：
先写好、再"临时改回"的文件仍按将要提交的内容判定；**工作区删掉这份文件也照样扫**（R6-1）。
覆盖边界：只看**当前内容**；历史提交里的泄露需另用 gitleaks / trufflehog 扫 git log。

规则（命中即失败）：
  abs_path      任意 Windows 绝对路径（盘符 + 根，如 C:\\Users\\x、D:\\corpus），
                仓库文档只允许 `<CORPUS_ROOT>` 这类占位符；合成测试数据用行内 allow 豁免
  home_path     POSIX 家目录 / /home/<name>、/Users/<name>
  personal_mail 非 GitHub noreply 的个人邮箱（QQ/163/126/Gmail/Outlook/Foxmail…）
  cn_mobile     中国大陆手机号（含 +86/0086 前缀与 -/空格 分组形态）
  unc_path      UNC 网络路径 \\\\HOST\\share（无盘符，abs_path 覆盖不到）
  secret        sk-… / AKIA… / api_key=… 形态的字面量密钥
  oversize      超过 512KB 的文本文件：直接命中阻断（填大文件不算绕过）
  corpus_meta   真实语料清单（meta/skip_log.json 等含来源文件名的文件）被跟踪

用法：
    python -m mianjing_kb.privacy_scan             # 扫已跟踪文件
    python -m mianjing_kb.privacy_scan --staged    # 只扫暂存区（pre-commit）
    python -m mianjing_kb.privacy_scan --json      # 机器可读
退出码：0 干净 / 1 有命中 / 2 不是 git 仓库或 git 不可用。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from mianjing_kb.kb.paths import is_link

REPO = Path(__file__).resolve().parents[1]

# T111：这几个变量会把 git 指向**另一个** 仓库/工作区/对象库，让 `list_files` 给出的清单
# 与随后 `REPO / rel` 读到的内容不同源（扫错集合、漏扫）。`GIT_INDEX_FILE` 故意保留——
# pre-commit 场景依赖"按当前 index 判"的语义。
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")

TEXT_EXT = {".py", ".md", ".txt", ".toml", ".yaml", ".yml", ".json", ".jsonl", ".csv",
            ".sql", ".ps1", ".bat", ".cfg", ".ini", ".html", ".js", ".ts", ".css",
            ".gitignore", ""}
# 超过此大小不再"静默跳过"而是命中（R6-2）：把文件填大不等于绕过全部规则。
SIZE_LIMIT = 512 * 1024

RULES = [
    # 任意 Windows 绝对路径：盘符 + 根分隔符，不限定第二级目录名。
    # 旧规则只认 Users/dev/utools/my-resource/Project/Infra 白名单前缀，
    # D:\corpus\x、E:\Data\y 这种同样泄露本机布局的路径会漏检。
    # 负向前瞻挡掉 URL（https:// 的 "s:/" 前一个字符是字母）。
    ("abs_path", re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")),
    # POSIX 家目录（Windows 侧已由 abs_path 覆盖）
    ("home_path", re.compile(r"/(?:home|Users)/[^\s/]+")),
    ("personal_mail", re.compile(r"[\w.+-]+@(?:qq|163|126|gmail|outlook|foxmail|sina|hotmail)\.com",
                                 re.IGNORECASE)),
    # 手机号容忍 +86/0086 前缀与常见的 -/空格 分组写法（R6-28）：
    # 旧 (?<!\d)1[3-9]\d{9} 会被 "+86138..." 的前导数字挡掉、漏检 138-1234-5678。
    ("cn_mobile", re.compile(r"(?<!\d)(?:(?:\+?86|0086)[ -]?)?1[3-9](?:[ -]?\d){9}(?!\d)")),
    # UNC 网络路径 \\HOST\SHARE：无盘符，abs_path 覆盖不到（R6-28）。
    # 必须带 share 段才命中：源码里的转义路径（"...\\tools\\..."）、LaTeX（\\min\\right）
    # 都是"双反斜杠+段"形态，靠 share 段把它们与真 UNC 区分开；主机名限 ASCII 防 CJK 相对路径误报。
    ("unc_path", re.compile(r"(?<![A-Za-z0-9_.])\\\\[A-Za-z0-9][A-Za-z0-9_.-]*\\[A-Za-z0-9$]")),
    ("secret", re.compile(
        r"(?:sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}"
        # 评审 T60：补齐常见凭据形态（GitHub PAT / Slack / Google API key / 私钥块）——
        # 原规则只认 sk-/AKIA/api_key，真实泄漏会漏检。
        r"|ghp_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[baprs]-[\w-]{10,}"
        r"|AIza[0-9A-Za-z_-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        r"|api[_-]?key\s*[=:]\s*[\"'][^\"'\s]{12,}[\"'])", re.IGNORECASE)),
]
BLOCKED_FILES = {"meta/skip_log.json"}
# 依赖锁里的哈希钉（`name==ver --hash=sha256:<64 hex>`）：十六进制串里连续 11 位数字
# 会被 cn_mobile 当成手机号（`requirements.runtime.lock.txt` 实测命中 3 行）。
# 只剥"哈希钉"这个上下文——裸的 64 位十六进制仍按 secret 规则扫，免得给真泄漏开口子。
HASH_PIN = re.compile(r"(?:--hash=[A-Za-z0-9]+:|(?:sha256|sha384|sha512|md5):)[0-9a-fA-F]{32,128}")
# JSON 里的哈希字段/哈希对象键不是手机号载体：`eval/chunk_gold/*.json` 的 doc_hash（16 位十六进制）
# 有概率含 11 位连续数字而被 cn_mobile 误判（holdout_seed_v2.json 实测命中 2 行）。只剥这两类
# JSON 形态（固定哈希字段名的值、16+ 位十六进制对象键）；正文里的裸十六进制照旧按规则扫。
JSON_HASH = re.compile(
    r'"(?:doc_hash|md_sha256|text_sha256|sha256|dataset_sha256|q_key|q_norm_hash)"'
    r'\s*:\s*"[0-9A-Fa-f_]{12,}"'
    r'|(?<=")[0-9A-Fa-f]{16,}(?="\s*:)')
# 自身含有规则字面量（正则与说明里必然出现本机路径样式），扫描时跳过自己，避免自我误报
SELF = "mianjing_kb/privacy_scan.py"
# 行内豁免（`privacy-scan: allow`）的允许范围（评审 T60）：只给测试、文档与评测数据用。
# 产品代码（mianjing_kb/、scripts/）一律不许靠注释放行——那样等于"加一行注释就让门禁变绿"。
ALLOW_PREFIXES = ("tests/", "docs/", "eval/")
ALLOW_SUFFIXES = (".md",)


def _git_env() -> dict[str, str]:
    """剔掉会改写"扫描哪个仓库"的环境变量（T111）。"""
    return {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}


def _git(*args: str) -> str:
    out = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=REPO,
                         capture_output=True, text=True, encoding="utf-8",
                         env=_git_env())
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "git 失败")
    return out.stdout


def list_files(staged: bool) -> list[str]:
    if staged:
        return [f for f in _git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines() if f]
    return [f for f in _git("ls-files").splitlines() if f]


def _staged_text(rel: str) -> str | None:
    """读暂存区 blob（而不是工作区文件）：改完又改回去也必须按将要提交的内容判。

    R6-46：旧实现借 _git 的严格 UTF-8 解码，含非法字节的 blob 会让 UnicodeDecodeError
    炸穿 pre-commit（报错不可读）。改为按字节取回、errors="replace" 解码——与工作区
    路径同口径；U+FFFD 单字符替换，ASCII 密钥连段不会因此断开。
    """
    out = subprocess.run(["git", "-c", "core.quotepath=false", "show", f":{rel}"],
                         cwd=REPO, capture_output=True, env=_git_env())
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", "replace")


def _staged_size(rel: str) -> int | None:
    """暂存 blob 的字节数（`git cat-file -s`），读内容之前先判大小。

    评审 M17：旧实现先把整个 blob 读成字符串再判 512KB——误 `git add` 一个几百 MB 的
    语料文件时，pre-commit 会先吃掉内存再报 `oversize`（非 staged 分支本来就是先 stat）。
    git 不可用/路径不在 index 里时返回 None，调用方退回"读完再判"的老口径。
    """
    out = subprocess.run(["git", "-c", "core.quotepath=false", "cat-file", "-s", f":{rel}"],
                         cwd=REPO, capture_output=True, env=_git_env())
    if out.returncode != 0:
        return None
    try:
        return int(out.stdout.strip() or b"0")
    except ValueError:
        return None


def scan(files: list[str], *, staged: bool = False, stats: dict | None = None) -> list[dict]:
    """扫给定文件；stats（可选）收集跳过原因，避免"扫了 0 个也算干净"。"""
    hits = []
    skipped = stats.setdefault("skipped", []) if stats is not None else None

    def _skip(rel: str, why: str) -> None:
        if skipped is not None:
            skipped.append({"file": rel, "why": why})

    for rel in files:
        p = REPO / rel
        if rel in BLOCKED_FILES:
            hits.append({"file": rel, "line": 0, "rule": "corpus_meta", "text": rel})
            continue
        if rel == SELF:
            _skip(rel, "规则字面量自我豁免")
            continue
        if Path(rel).suffix.lower() not in TEXT_EXT:
            _skip(rel, "非文本扩展名")
            continue
        if staged:
            # R6-1/R6-2：暂存模式一切以 index blob 为准——工作区是否还有这份文件、
            # 工作区多大，都不影响"将要提交的内容"是否被扫描。
            size = _staged_size(rel)          # M17：先量大小，超限就不读内容
            if size is not None and size > SIZE_LIMIT:
                hits.append({"file": rel, "line": 0, "rule": "oversize",
                             "text": f"blob {size} 字节"})
                continue
            text = _staged_text(rel)
            if text is None:
                hits.append({"file": rel, "line": 0, "rule": "staged_unreadable", "text": rel})
                continue
            if size is None and len(text.encode("utf-8", "replace")) > SIZE_LIMIT:
                hits.append({"file": rel, "line": 0, "rule": "oversize",
                             "text": f"blob {len(text)} chars"})
                continue
        else:
            # T112：工作区分支不能跟随链接——staged 分支读的是 blob（不跟随），
            # 这里若用 p.is_file() 解引用，仓库内一条指向仓库外的链接就能把外部内容读进来，
            # 同一门禁变成两套口径。链接一律跳过并留痕。
            if is_link(p):
                _skip(rel, "工作区文件是符号链接/reparse point（不跟随；--staged 按 blob 判）")
                continue
            if not p.is_file():
                _skip(rel, "工作区文件不存在（--staged 按 blob 判定）")
                continue
            if p.stat().st_size > SIZE_LIMIT:
                hits.append({"file": rel, "line": 0, "rule": "oversize",
                             "text": f"{p.stat().st_size} 字节"})
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError as ex:
                _skip(rel, f"读取失败: {ex}")
                continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if "privacy-scan: allow" in line:
                # 评审 T60：豁免只给测试/文档/评测数据；产品代码里出现即判命中——
                # 否则"加一行注释就让门禁变绿"，且没有任何审计痕迹。
                if not _allow_scope_ok(rel):
                    hits.append({"file": rel, "line": lineno, "rule": "allow_outside_scope",
                                 "text": "只允许在 tests/、docs/、eval/ 或 .md 中使用行内豁免"})
                    continue
                # 豁免行计数进 stats，供 --json / CI 断言（防止豁免行悄悄增长）。
                if stats is not None:
                    stats["allow_lines"] = stats.get("allow_lines", 0) + 1
                continue
            norm = JSON_HASH.sub("", HASH_PIN.sub("", line))
            for rule, rx in RULES:
                m = rx.search(norm)
                if m:
                    hits.append({"file": rel, "line": lineno, "rule": rule,
                                 "text": _mask(m.group(0))})
                    break
    return hits


def _allow_scope_ok(rel: str) -> bool:
    """行内豁免的适用范围（评审 T60）：测试 / 文档 / 评测数据，或任何 .md。"""
    if rel.startswith(ALLOW_PREFIXES):
        return True
    return Path(rel).suffix.lower() in ALLOW_SUFFIXES


def _mask(s: str) -> str:
    return s[:4] + "***" if len(s) > 4 else "***"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="隐私 / 密钥门禁")
    ap.add_argument("--staged", action="store_true", help="只扫暂存区（pre-commit 用）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args(argv)
    try:
        files = list_files(args.staged)
    except (RuntimeError, FileNotFoundError) as ex:
        print(f"[error] 无法读取 git 文件列表：{ex}", file=sys.stderr)
        return 2
    hits = scan(files, staged=args.staged, stats=(stats := {}))
    skipped = stats.get("skipped") or []
    if args.json:
        print(json.dumps({"scanned": len(files), "hits": hits, "skipped": skipped,
                          "allow_lines": stats.get("allow_lines", 0)},
                         ensure_ascii=False, indent=1))
    else:
        print(f"[scan] {len(files)} 个文件（跳过 {len(skipped)}），命中 {len(hits)} 处，"
              f"豁免行 {stats.get('allow_lines', 0)}")
        for s in skipped:
            print(f"  [skip] {s['file']}  {s['why']}")
        for h in hits:
            print(f"  {h['file']}:{h['line']}  [{h['rule']}]  {h['text']}")
        if hits:
            print("\n[block] 请改成占位符（如 <CORPUS_ROOT>）或把个人信息移出仓库后再提交",
                  file=sys.stderr)
    return 1 if hits else 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
