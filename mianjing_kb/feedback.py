# -*- coding: utf-8 -*-
"""本地检索反馈：把“这条不对/没搜到”写入 JSONL，供人工回流金标与抽检。

只写本地文件，不联网、不改库，避免把未审核的用户标记直接混入事实源。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb.kb import config  # noqa: E402

DEFAULT_LOG = Path(config.BUILD_DIR) / "feedback.jsonl"
REASONS = ("wrong_answer", "wrong_question", "missing", "other")


def record_feedback(query: str, *, qid: int | None = None, reason: str = "wrong_answer",
                    note: str = "", out: Path | str | None = None) -> tuple[Path, dict]:
    if reason not in REASONS:
        raise ValueError(f"reason 必须是 {REASONS} 之一")
    path = Path(out) if out else DEFAULT_LOG
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
           "query": query, "qid": qid, "reason": reason, "note": note}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path, rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="记录检索错答/漏搜反馈（本地 JSONL，不改库）")
    ap.add_argument("query", nargs="+", help="原始查询串")
    ap.add_argument("--qid", type=int, default=None, help="被标记的题目 qid（没搜到时留空）")
    ap.add_argument("--reason", choices=REASONS, default="wrong_answer")
    ap.add_argument("--note", default="", help="可选的简短说明")
    ap.add_argument("--out", default=str(DEFAULT_LOG), help="反馈 JSONL 路径")
    args = ap.parse_args(argv)
    query = " ".join(args.query).strip()
    if not query:
        print(json.dumps({"error": "query 不能为空"}, ensure_ascii=False))
        return 2
    path, rec = record_feedback(query, qid=args.qid, reason=args.reason,
                                note=args.note, out=args.out)
    print(json.dumps({"recorded": str(path), **rec}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
