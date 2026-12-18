# -*- coding: utf-8 -*-
"""LLM 只返回题目起始行号的影子对比（kb chunk-llm-shadow）。

约束（对应外部建议 §3）：
- LLM 只负责从带行号文本中挑出「题目题干第一行」的行号，不返回/改写原文，不负责答案边界；
- 行号仍以 `extract.text_of(md)` 输出的 1-based 行号为唯一坐标；代码只接受 JSON
  `{"starts": [int, ...]}`，并拒绝越界/非整数项；
- 与现行 `chunk_v2` 在**同一固定窗口**内的预测起点做影子对比（重合/仅规则/仅 LLM/Jaccard），
  不把“与规则一致”当准确率；真准确率仍需人工 gold 标注；
- 输出只含行号与计数，不含语料原文；不写库、不改切题器。

用法：
    kb chunk-llm-shadow --manifest eval/chunk_gold/dev_seed.json --limit 10
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import chunk_gold, chunk_holdout, chunk_regress, extract, llm_client  # noqa: E402
from mianjing_kb.kb import config, db as kbdb  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPT_VERSION = "line-starts-v1"
OUT_FILE = REPO_ROOT / "build" / "chunk_llm_shadow.json"

SYSTEM_PROMPT = (
    "你只做面试题起始行定位，不改写原文、不切答案、不输出原文。"
    "只返回严格 JSON：{\"starts\": [行号, ...]}。"
    "规则：行号必须是用户给出的行号列中的整数；只标每道独立面试题题干的第一行；"
    "不标标题、目录、选项、答案正文、代码或叙述句；同一题只标一次；不确定就不标。"
)


def build_messages(lines: list[str], ws: int, we: int, doc_shape: str) -> tuple[str, str]:
    """生成带绝对行号的窗口文本 prompt（不把答案或全文发出去，只发窗口）。"""
    row_lines = []
    for i in range(ws, min(we, len(lines)) + 1):
        row_lines.append(f"{i} | {lines[i - 1]}")
    user = (f"文档形态候选：{doc_shape or '未知'}；行号范围：{ws}-{we}。\n"
            "下面每行前是 1-based 绝对行号；请只返回其中的题目起始行号：\n"
            + "\n".join(row_lines))
    return SYSTEM_PROMPT, user


def parse_starts(obj, ws: int, we: int) -> tuple[list[int], list[dict]]:
    """校验 LLM JSON：只接受 {"starts":[int,...]}，越界/非整数记 invalid 并丢弃。"""
    if not isinstance(obj, dict) or not isinstance(obj.get("starts"), list):
        raise ValueError("LLM 返回不符合 {\"starts\": [int, ...]}")
    valid: set[int] = set()
    invalid: list[dict] = []
    for item in obj["starts"]:
        if isinstance(item, bool) or not isinstance(item, int):
            invalid.append({"value": item, "reason": "not_int"})
            continue
        if not (ws <= item <= we):
            invalid.append({"value": item, "reason": "out_of_window"})
            continue
        valid.add(item)
    return sorted(valid), invalid


def compare_starts(rule_starts: list[int], llm_starts: list[int]) -> dict:
    rule = set(rule_starts)
    llm = set(llm_starts)
    inter = sorted(rule & llm)
    union = rule | llm
    return {
        "rule_starts": sorted(rule),
        "llm_starts": sorted(llm),
        "matched": inter,
        "rule_only": sorted(rule - llm),
        "llm_only": sorted(llm - rule),
        "rule_count": len(rule),
        "llm_count": len(llm),
        "matched_count": len(inter),
        "jaccard": round(len(inter) / len(union), 4) if union else 1.0,
    }


def _targets_from_manifest(path: Path, doc_hashes: list[str] | None,
                           limit: int) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    docs = data.get("docs") or {}
    wanted = set(doc_hashes or [])
    out = []
    for dh in sorted(docs):
        if wanted and dh not in wanted:
            continue
        rec = docs[dh] or {}
        if rec.get("status") not in (None, "ok"):
            continue
        out.append({"doc_hash": dh,
                    "doc_shape_guess": rec.get("doc_shape_guess") or "",
                    "category": rec.get("category") or ""})
    if limit and limit > 0:
        out = out[:limit]
    return out


def run_shadow(conn: sqlite3.Connection, corpus_root: Path, targets: list[dict],
               ask_fn, *, window_lines: int = 120) -> dict:
    """对目标篇跑规则 ↔ LLM 起点影子对比；ask_fn(system, user) -> dict|None。

    非正 `window_lines` 会产生空窗口（规则与 LLM 起点都为空、Jaccard 假 1.0），
    必须在入口拒绝，不能当作“完全一致”计入 summary。
    """
    if window_lines < 1:
        raise ValueError(f"chunk-llm-shadow window_lines 必须 >= 1：{window_lines}")
    docs: dict[str, dict] = {}
    tot = collections.Counter()
    for t in targets:
        dh = t["doc_hash"]
        resolved = chunk_regress.resolve_text(conn, corpus_root, dh)
        prod_text = None
        if resolved is not None:
            try:
                prod_text = extract.text_of(resolved[2])
            except Exception:
                prod_text = None
        if resolved is None or prod_text is None:
            docs[dh] = {"status": "unresolved", "doc_hash": dh,
                        "doc_shape_guess": t.get("doc_shape_guess") or ""}
            continue
        lines = prod_text.splitlines()
        if not lines:
            # 空文本没有可比窗口（`_window_for` 返回 null 端点），不与“一致”混计。
            docs[dh] = {"status": "empty_text", "doc_hash": dh,
                        "doc_shape_guess": t.get("doc_shape_guess") or "",
                        "md_sha256": resolved[1],
                        "text_sha256": chunk_gold._digest_text(prod_text)}
            tot["docs_empty"] += 1
            continue
        preds = chunk_gold.predict_lines(prod_text)
        pred_starts = [p["line_start"] for p in preds]
        text_sha = chunk_gold._digest_text(prod_text)
        ws, we, rule = chunk_holdout._window_for(lines, dh, text_sha, window_lines)
        rule_starts = sorted({s for s in pred_starts if ws <= s <= we})
        rec = {
            "doc_hash": dh,
            "status": "ok",
            "doc_shape_guess": t.get("doc_shape_guess") or "",
            "md_sha256": resolved[1],
            "text_sha256": chunk_gold._digest_text(prod_text),
            "window_start_line": ws,
            "window_end_line": we,
            "window_rule": rule,
        }
        system, user = build_messages(lines, ws, we, rec["doc_shape_guess"])
        try:
            obj = ask_fn(system, user)
            rec["llm_raw_type"] = type(obj).__name__
            if obj is None:
                rec["status"] = "llm_parse_failed"
                rec["error"] = "LLM 响应解析失败或为空"
                llm_starts, invalid = [], []
            else:
                llm_starts, invalid = parse_starts(obj, ws, we)
        except Exception as ex:
            rec["status"] = "llm_failed"
            rec["error"] = str(ex)[:300]
            llm_starts, invalid = [], []
        rec.update(compare_starts(rule_starts, llm_starts))
        rec["invalid_start_items"] = invalid
        docs[dh] = rec
        if rec["status"] == "ok":
            tot["docs_ok"] += 1
            tot["rule_starts"] += rec["rule_count"]
            tot["llm_starts"] += rec["llm_count"]
            tot["matched"] += rec["matched_count"]
            tot["jaccard_sum"] += rec["jaccard"]
    n_ok = tot["docs_ok"]
    summary = {
        "docs_total": len(docs),
        "docs_ok": n_ok,
        "docs_empty": tot["docs_empty"],
        "rule_starts": tot["rule_starts"],
        "llm_starts": tot["llm_starts"],
        "matched": tot["matched"],
        "mean_jaccard": round(tot["jaccard_sum"] / n_ok, 4) if n_ok else None,
        "note": "影子对比只表示与现行规则的起点一致程度，不是准确率；准确率需人工 gold",
    }
    return {"schema": 1, "kind": "chunk_llm_shadow", "prompt_version": PROMPT_VERSION,
            "created_at": date.today().isoformat(),
            "config": {"window_lines": window_lines},
            "summary": summary, "docs": docs}


def _make_ask(verbose: bool = False):
    cfg = llm_client.resolve_config()

    def ask(system: str, user: str):
        r = llm_client.chat_json(cfg, system, user, max_tokens=512)
        if verbose:
            print(f"[llm] {cfg.get('model')} tokens={r.get('tokens')} "
                  f"latency_ms={r.get('latency_ms')}", file=sys.stderr)
        return r.get("obj") if not r.get("parse_failed") else None

    return ask, cfg


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="LLM 只返回题目起始行号的影子对比（不写库）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--manifest", default=str(REPO_ROOT / "eval" / "chunk_gold" / "dev_seed.json"))
    ap.add_argument("--doc-hash", action="append", default=[], help="只跑指定 doc_hash，可多次")
    ap.add_argument("--limit", type=int, default=0, help="最多跑几篇（0=全部）")
    ap.add_argument("--window-lines", type=int, default=120,
                    help="比较窗口行数，必须 >= 1（非法值以退出码 2 结束）")
    ap.add_argument("--out", default=str(OUT_FILE))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.window_lines < 1:
        ap.error(f"--window-lines 必须 >= 1（收到 {args.window_lines}）")
    try:
        targets = _targets_from_manifest(Path(args.manifest), args.doc_hash, args.limit)
    except (OSError, ValueError) as ex:
        ap.error(f"读取 manifest 失败：{ex}")
    if not targets:
        print("[warn] 没有可跑的文档（检查 --manifest / --doc-hash）")
        return 1
    try:
        ask_fn, cfg = _make_ask()
    except llm_client.ConfigError as ex:
        print(f"[config] {ex}")
        return 2
    conn = _ro_conn(Path(args.db))
    try:
        data = run_shadow(conn, Path(args.corpus_root), targets, ask_fn,
                          window_lines=args.window_lines)
    finally:
        conn.close()
    data["config"].update({"provider": cfg.get("provider"), "model": cfg.get("model")})
    dst = Path(args.out)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(data["summary"], ensure_ascii=False, indent=1))
    else:
        s = data["summary"]
        print(f"[ok] LLM 起点影子 {s['docs_ok']}/{s['docs_total']} 篇 → {dst}")
        print(f"     rule={s['rule_starts']} llm={s['llm_starts']} matched={s['matched']} "
              f"mean_jaccard={s['mean_jaccard']}（一致度，不是准确率）")
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
