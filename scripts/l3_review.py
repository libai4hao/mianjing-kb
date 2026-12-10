# -*- coding: utf-8 -*-
"""L3 抽样标注工具：标题题答案里"像真题却被吞"的编号行 → 人工核对清单（CSV）。

背景见 `docs/64` §3.3 第 3 条与 §4.12：无编号标题题把 `last_qid` 置 0，`implicit_list`
的 `last_qid == 0` 通配判据会把后续空行前置的编号行一律按答案列表吸收。要改判据得先
知道"被吞的到底是答案列举还是真题"，本工具只做**候选筛选**（不下结论），把证据摊平成
一张表给人标：

- A 档：编号行以问号收尾——答案正文里出现问句本身就可疑；
- B 档：编号行后面跟空行 + 非编号正文（像自带答案段的真题）；
- C 档：其余编号行（大概率是正常答案列举，作抽样对照用）。

用法（语料根缺省读环境变量 KB_CORPUS_ROOT，也可显式传）：
    python scripts/l3_review.py --root <语料根> --out build/l3_review.csv
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mianjing_kb import chunker          # noqa: E402

NUM_LEAF = re.compile(r'^(\d{1,3})[.、．]\s*(\S.*)$')            # `1. 题干` / `2、题干`
NUM_HIER = re.compile(r'^(\d{1,3}(?:[.．]\d{1,3})+)\s+(\S.*)$')   # `3.1 题干`（层级编号 + 空格）
CJK = re.compile(r'[\u4e00-\u9fff]')
CODEISH = re.compile(r'[<>{}=;]')
SKIP_DIRS = ("21-面经数据库", "20-题库MD")


def parse_num(line: str):
    """把一行拆成 (编号, 编号后的正文)；不是编号行返回 None。

    只认两种形状：单级编号带分隔符（`1.` / `2、`），或层级编号后接空格（`3.1 …`）。
    这样 `1 准备阶段`、`3    <dubbo:reference …>` 这类不会被误当题号。
    """
    s = line.strip()
    for pat in (NUM_HIER, NUM_LEAF):
        m = pat.match(s)
        if m:
            return m.group(1), m.group(2)
    return None


def is_num_line(line: str) -> bool:
    """编号行，且正文不像文档里粘贴的代码片段。"""
    got = parse_num(line)
    if not got:
        return False
    body = got[1]
    return not (not CJK.search(body) and CODEISH.search(body))


def is_heading_item(text: str, item: dict) -> bool:
    """题块是否来自标题行（`#...`）——L3 只发生在"无编号标题题"后面。"""
    span = item.get("span") or [0, 0]
    line_start = text.rfind("\n", 0, span[0]) + 1
    line_end = text.find("\n", line_start)
    head = text[line_start: line_end if line_end >= 0 else len(text)]
    return head.lstrip().startswith("#")


def grade(a_lines: list[str], i: int) -> str:
    """给单条编号行分档（见模块 docstring）。"""
    got = parse_num(a_lines[i])
    if not got or not is_num_line(a_lines[i]):
        return "C"
    if got[1].strip().endswith(("？", "?")):
        return "A"
    j = i + 1
    while j < len(a_lines) and not a_lines[j].strip():
        j += 1
    if j > i + 1 and j < len(a_lines) and not is_num_line(a_lines[j]):
        return "B"
    return "C"


def fenced_lines(a_lines: list[str]) -> set[int]:
    """答案里代码围栏内部的行走号——那里面的 `3 <dubbo:reference …>` 不是题号。"""
    inside, out = False, set()
    for i, ln in enumerate(a_lines):
        if ln.strip().startswith(("```", "~~~")):
            inside = not inside
            out.add(i)
            continue
        if inside:
            out.add(i)
    return out


def collect(root: Path) -> tuple[list[dict], int, int]:
    rows: list[dict] = []
    docs = blocks = 0
    for p in sorted(root.rglob("*.md")):
        if any(s in str(p) for s in SKIP_DIRS):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        docs += 1
        try:
            res = chunker.chunk_v2(text)
        except Exception:                                  # noqa: BLE001 —— 单篇失败不阻塞
            continue
        for it in res["items"]:
            if not is_heading_item(text, it):
                continue
            a_lines = (it.get("a") or "").splitlines()
            fences = fenced_lines(a_lines)
            hits = [i for i, ln in enumerate(a_lines)
                    if i not in fences and is_num_line(ln)]
            if not hits:
                continue
            blocks += 1
            for i in hits:
                rows.append({
                    "档": grade(a_lines, i),
                    "文档": p.name,
                    "标题题干": it.get("q", "")[:60],
                    "编号行": a_lines[i].strip()[:80],
                    "编号": parse_num(a_lines[i])[0],
                    "后一行": next((x.strip()[:50] for x in a_lines[i + 1:] if x.strip()), ""),
                    "答案长度": len(it.get("a") or ""),
                })
    return rows, docs, blocks


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="L3 抽样标注：生成人工核对清单")
    ap.add_argument("--root", default=None,
                    help="语料根；缺省读环境变量 KB_CORPUS_ROOT")
    ap.add_argument("--out", default="build/l3_review.csv", help="输出 CSV")
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 行（默认全量）")
    ap.add_argument("--per-doc", type=int, default=5,
                    help="B/C 档每篇最多取几行做抽样（默认 5；A 档全留）")
    ap.add_argument("--with-c", action="store_true", help="连 C 档（大概率是正常列举）也写进清单")
    args = ap.parse_args(argv)
    root = args.root or os.environ.get("KB_CORPUS_ROOT")
    if not root:
        ap.error("缺语料根：传 --root，或设 KB_CORPUS_ROOT")
    rows, docs, blocks = collect(Path(root))
    order = {"A": 0, "B": 1, "C": 2}
    rows.sort(key=lambda r: (order[r["档"]], r["文档"], r["编号行"]))
    if not args.with_c:
        rows = [r for r in rows if r["档"] != "C"]
    seen: dict[tuple[str, str], int] = {}
    kept = []
    for r in rows:
        key = (r["档"], r["文档"])
        if r["档"] != "A" and seen.get(key, 0) >= args.per_doc:
            continue
        seen[key] = seen.get(key, 0) + 1
        kept.append(r)
    rows = kept
    if args.limit:
        rows = rows[: args.limit]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["档", "文档", "标题题干", "编号行", "编号",
                                           "后一行", "答案长度"])
        w.writeheader()
        w.writerows(rows)
    cnt = {g: sum(1 for r in rows if r["档"] == g) for g in "ABC"}
    print(f"扫描 md {docs} 篇；标题题答案里含编号行的题块 {blocks}；写入 {len(rows)} 行"
          f"（A {cnt['A']} / B {cnt['B']} / C {cnt['C']}）→ {out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
