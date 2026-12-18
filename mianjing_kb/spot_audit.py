# -*- coding: utf-8 -*-
"""refresh 前独立随机抽检：随机抽取 N 题，附原文摘录与标签，输出人工核对工作表。

与固定抽检集（qcheck）互补：每次独立随机（seed 写入输出便于复盘），不参与基线比较，
用于在发布前人工核对「切题、答案、标签」三项。默认只读产库。
"""
from __future__ import annotations

import argparse
import json
import random
import secrets
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))

from mianjing_kb.kb import config, db as kbdb  # noqa: E402

DEFAULT_N = 20


def _source_excerpt(db_path: Path, doc_hash: str, q_text: str,
                    source_root: Path | None = None) -> str:
    """尽量从题库 md 原文中截取题干附近片段；找不到原文返回空串。"""
    con = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    try:
        row = con.execute("SELECT md_rel FROM document_products WHERE doc_hash=?",
                          (doc_hash,)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        con.close()
    if not row or not row[0]:
        return ""
    rel = row[0]
    roots = [source_root] if source_root else [Path(config.QUESTION_MD_DIR), Path(config.CORPUS_ROOT)]
    p = next((r / rel for r in roots if (r / rel).is_file()), None)
    if p is None:
        return f"（原文未找到：{rel}）"
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as ex:
        return f"（原文读取失败：{rel}：{ex}）"
    needle = (q_text or "").strip().splitlines()[0][:18] if (q_text or "").strip() else ""
    pos = text.find(needle) if needle else -1
    if pos < 0:
        return f"（原文：{rel}，未定位到题干片段，首 300 字）\n{text[:300]}"
    start = max(0, pos - 120)
    return f"（原文：{rel}）\n{text[start:pos + 420]}"


def sample(db_path: Path | str | None = None, n: int = DEFAULT_N,
           seed: int | None = None, source_root: Path | None = None) -> dict:
    path = Path(db_path) if db_path else Path(config.DB_PATH)
    rng = random.Random(seed) if seed is not None else random.Random(secrets.randbits(32))
    used_seed = seed if seed is not None else rng.randint(0, 2**31 - 1)
    if seed is None:
        rng = random.Random(used_seed)
    con = sqlite3.connect(kbdb.ro_uri(path), uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT qid, doc_hash, seq, q_text, COALESCE(a_text,'') AS a_text, "
            "COALESCE(qtype,'') AS qtype, COALESCE(difficulty,'') AS difficulty, "
            "COALESCE(topic,'') AS topic, COALESCE(tags,'') AS tags, "
            "COALESCE(answer_state,'') AS answer_state, "
            "COALESCE(answer_source,'') AS answer_source "
            "FROM questions ORDER BY qid"
        ).fetchall()
    finally:
        con.close()
    n = max(0, min(int(n), len(rows)))
    picked = rng.sample(rows, n) if n else []
    records = []
    for r in picked:
        rec = dict(r)
        rec["source_excerpt"] = _source_excerpt(path, r["doc_hash"], r["q_text"] or "",
                                                source_root)
        records.append(rec)
    return {"generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "db": str(path), "n": n, "seed": used_seed, "records": records}


def render_markdown(data: dict) -> str:
    lines = [
        "# refresh 前独立随机抽检工作表", "",
        f"- 生成时间：{data['generated_at']}",
        f"- 来源库：`{data['db']}`",
        f"- 样本数：{data['n']}，随机种子：{data['seed']}（复跑：`--n {data['n']} --seed {data['seed']}`）",
        "- 核对方式：逐条对照原文检查「切题 / 答案 / 标签」；",
        "  失败项记录 qid 与原因，回流 `kb feedback` 或台账；新增回归/系统性问题修复后再 refresh。", "",
    ]
    for i, r in enumerate(data.get("records") or [], 1):
        lines += [
            f"## {i}. qid={r['qid']}  doc={r['doc_hash']}", "",
            f"- 题干：{r['q_text']}",
            f"- 答案：{r['a_text'] if (r.get('a_text') or '').strip() else '（空答案）'}",
            f"- 标签：qtype={r.get('qtype') or '-'}；difficulty={r.get('difficulty') or '-'}；"
            f"topic={r.get('topic') or '-'}；tags={r.get('tags') or '-'}",
            f"- 状态：answer_state={r.get('answer_state') or '-'}；"
            f"answer_source={r.get('answer_source') or '-'}", "",
            f"- 原文摘录：{r.get('source_excerpt') or '（无）'}", "",
            "- 复核：[ ] 切题正确　[ ] 答案正确　[ ] 标签正确　备注：", "",
        ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="refresh 前独立随机抽检（只读）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--n", type=int, default=DEFAULT_N)
    ap.add_argument("--seed", type=int, default=None, help="可选固定种子；缺省系统随机")
    ap.add_argument("--md", default="", help="工作表 Markdown 输出路径")
    ap.add_argument("--json-out", default="", help="结构化样本输出路径（可选）")
    args = ap.parse_args(argv)
    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"库不存在：{path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    data = sample(path, args.n, args.seed)
    md = render_markdown(data)
    if args.md:
        out = Path(args.md)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
    if args.json_out:
        outj = Path(args.json_out)
        outj.parent.mkdir(parents=True, exist_ok=True)
        outj.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"db": data["db"], "n": data["n"], "seed": data["seed"],
                      "md": args.md or None, "json": args.json_out or None,
                      "sample_qids": [r["qid"] for r in data["records"]]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
