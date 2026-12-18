# -*- coding: utf-8 -*-
"""refresh 前独立随机抽检：随机抽取 N 题，附原文摘录与标签，输出人工核对工作表。

与固定抽检集（qcheck）互补：每次独立随机（seed 写入输出便于复盘），不参与基线比较，
用于在发布前人工核对「切题、答案、标签」三项。默认只读产库。

口径（2026-12-19 复核 P2-7）：
- 只从 `record_status='active'` 的题里抽（迁移 034 的 excluded/retired 不进样本）；
- 按 (answer_source, answer_state) 分层轮转抽样，避免某类回答独占样本；
- 20 题在 90% 准确率下 95% 置信区间约 ±13%：输出明确标注为「冒烟检查」，不是质量结论；
- 原文定位优先用 span 偏移，其次用题干全文出现位置并用答案开头消歧（避开目录/重复题干）。
"""
from __future__ import annotations

import argparse
import json
import random
import re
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
SMOKE_NOTE = ("本表是**冒烟检查**（默认 {n} 题，90% 准确率下 95% 置信区间约 ±13%），"
              "只用于发布前哨兵，不构成质量结论；需要结论请用全量金标或分层加量标注。")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _locate(text: str, q_text: str, a_text: str = "",
            span_start: int | None = None) -> int:
    """在原文中定位题干：span 命中优先；否则取题干全文所有出现位置，用答案开头消歧，再退最后出现。"""
    q = (q_text or "").strip()
    if not q:
        return -1
    if span_start is not None and 0 <= span_start < len(text):
        head = _norm(q)[:12]
        if head and head in _norm(text[max(0, span_start - 20):span_start + 120]):
            return span_start
    needle = q.splitlines()[0].strip()
    positions = []
    start = 0
    while needle:
        i = text.find(needle, start)
        if i < 0:
            break
        positions.append(i)
        start = i + max(1, len(needle))
    if not positions and len(needle) > 18:
        short = needle[:18]
        start = 0
        while short:
            i = text.find(short, start)
            if i < 0:
                break
            positions.append(i)
            start = i + max(1, len(short))
    if not positions:
        return -1
    if len(positions) == 1:
        return positions[0]
    a_head = _norm((a_text or "").strip()[:24])
    if a_head:
        for pos in positions:
            if a_head in _norm(text[pos:pos + 400]):
                return pos
    # 目录/索引通常在最前：多处出现且无答案可消歧时取靠后的正文位置
    return positions[-1]


def _stored_shapes(db_path: Path, doc_hashes: set[str]) -> dict[str, tuple[str, str]]:
    """取 source_documents 已回填的形态列（035 迁移；列不存在/空串返回空，调用方再启发式兜底）。"""
    if not doc_hashes:
        return {}
    con = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "source_documents" not in tables:
            return {}
        cols = {r[1] for r in con.execute("PRAGMA table_info(source_documents)")}
        if "doc_shape_guess" not in cols:
            return {}
        conf_col = "doc_shape_confidence" if "doc_shape_confidence" in cols else "''"
        marks = ",".join("?" for _ in doc_hashes)
        out = {}
        for dh, shape, conf in con.execute(
                f"SELECT doc_hash, COALESCE(doc_shape_guess,''), COALESCE({conf_col},'') "
                f"FROM source_documents WHERE doc_hash IN ({marks})", tuple(doc_hashes)):
            if shape:
                out[str(dh)] = (str(shape), str(conf or "low"))
        return out
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def _doc_meta(db_path: Path, doc_hashes: set[str]) -> dict[str, dict]:
    """取样本涉及文档的 md_rel/category（只读，供形态候选画像用）。"""
    if not doc_hashes:
        return {}
    con = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    con.row_factory = sqlite3.Row
    meta: dict[str, dict] = {h: {"md_rel": "", "category": ""} for h in doc_hashes}
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "document_products" in tables:
            cols = {r[1] for r in con.execute("PRAGMA table_info(document_products)")}
            rel_col = "md_rel" if "md_rel" in cols else None
            if rel_col:
                marks = ",".join("?" for _ in doc_hashes)
                for r in con.execute(
                        f"SELECT doc_hash, {rel_col} FROM document_products "
                        f"WHERE doc_hash IN ({marks})", tuple(doc_hashes)):
                    meta[str(r[0])]["md_rel"] = r[1] or ""
        if "source_documents" in tables:
            cols = {r[1] for r in con.execute("PRAGMA table_info(source_documents)")}
            if "category" in cols:
                marks = ",".join("?" for _ in doc_hashes)
                for r in con.execute(
                        f"SELECT doc_hash, category FROM source_documents "
                        f"WHERE doc_hash IN ({marks})", tuple(doc_hashes)):
                    meta[str(r[0])]["category"] = r[1] or ""
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return meta


def _guess_shapes(db_path: Path, doc_hashes: set[str],
                  source_root: Path | None = None) -> dict[str, tuple[str, str]]:
    """对样本文档跑 `chunk_seed.guess_doc_shape` 启发式形态候选（仅标注参考，非 gold 标签）。"""
    from mianjing_kb import chunk_seed, extract  # 延迟导入：避免纯抽检开头就加载 chunker/extract

    meta = _doc_meta(db_path, doc_hashes)
    roots = [source_root] if source_root else [Path(config.QUESTION_MD_DIR), Path(config.CORPUS_ROOT)]
    out: dict[str, tuple[str, str]] = {}
    for dh in doc_hashes:
        rel = (meta.get(dh) or {}).get("md_rel") or ""
        category = (meta.get(dh) or {}).get("category") or ""
        p = next((r / rel for r in roots if rel and (r / rel).is_file()), None)
        if p is None:
            out[dh] = ("未知", "low")
            continue
        try:
            text = extract.text_of(p)
        except Exception:  # noqa: BLE001
            text = None
        if not text:
            out[dh] = ("未知", "low")
            continue
        feat = chunk_seed.text_features(text, 0)
        out[dh] = chunk_seed.guess_doc_shape(feat, "", category)
    return out


def _source_excerpt(db_path: Path, doc_hash: str, q_text: str,
                    source_root: Path | None = None, a_text: str = "",
                    span_start: int | None = None) -> str:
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
    pos = _locate(text, q_text, a_text, span_start)
    if pos < 0:
        return f"（原文：{rel}，未定位到题干片段，首 300 字）\n{text[:300]}"
    start = max(0, pos - 120)
    return f"（原文：{rel}）\n{text[start:pos + 420]}"


def _pick_stratified(rows: list, n: int, rng: random.Random) -> list:
    """按 (形态候选, answer_source, answer_state) 分层轮转抽样；形态未回填时退化为后两维。

    层内顺序由 rng 决定（可复现）。行的形态来自 `source_documents.doc_shape_guess`（035 回填列），
    没有该列/空串时不参与分层，保持旧抽样行为。
    """
    if n <= 0 or not rows:
        return []
    strata: dict[tuple[str, ...], list] = {}
    for r in rows:
        shape = (r.get("doc_shape_persisted") if isinstance(r, dict) else "") or ""
        key_part = (shape,) if shape else ()
        key = key_part + ((r["answer_source"] if "answer_source" in r.keys() else "") or "source",
                          (r["answer_state"] if "answer_state" in r.keys() else "") or "unknown")
        strata.setdefault(key, []).append(r)
    keys = sorted(strata)
    rng.shuffle(keys)
    for k in keys:
        rng.shuffle(strata[k])
    picked = []
    idx = {k: 0 for k in keys}
    while len(picked) < n:
        progressed = False
        for k in keys:
            if idx[k] < len(strata[k]) and len(picked) < n:
                picked.append(strata[k][idx[k]])
                idx[k] += 1
                progressed = True
        if not progressed:
            break
    return picked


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
        cols = {r[1] for r in con.execute("PRAGMA table_info(questions)")}
        opt = ("qtype", "difficulty", "topic", "tags", "answer_state", "answer_source",
               "span_start")
        pick = ["qid", "doc_hash", "seq", "q_text", "COALESCE(a_text,'') AS a_text"]
        pick += [f"COALESCE({c},'') AS {c}" if c != "span_start"
                 else "span_start" for c in opt if c in cols]
        for c in opt:
            if c not in cols:
                pick.append(f"'' AS {c}")
        where = " WHERE COALESCE(record_status,'active')='active'" if "record_status" in cols else ""
        rows = con.execute(
            f"SELECT {', '.join(pick)} FROM questions{where} ORDER BY qid"
        ).fetchall()
    finally:
        con.close()
    stored = _stored_shapes(path, {str(r["doc_hash"] or "") for r in rows})
    rows = [dict(r) for r in rows]
    for r in rows:
        r["doc_shape_persisted"] = stored.get(str(r["doc_hash"] or ""), ("", ""))[0]
    n = max(0, min(int(n), len(rows)))
    picked = _pick_stratified(rows, n, rng)
    missing = {str(r["doc_hash"] or "") for r in picked
               if not stored.get(str(r["doc_hash"] or ""))}
    shapes = _guess_shapes(path, missing, source_root)
    records = []
    for r in picked:
        rec = dict(r)
        rec.pop("doc_shape_persisted", None)   # 仅抽样分层内部使用，不泄露到输出
        dh = str(r["doc_hash"] or "")
        if stored.get(dh):
            shape, conf = stored[dh]
            rec["doc_shape_source"] = "db"
        else:
            shape, conf = shapes.get(dh, ("未知", "low"))
            rec["doc_shape_source"] = "heuristic"
        rec["doc_shape_guess"] = shape
        rec["doc_shape_confidence"] = conf
        rec["source_excerpt"] = _source_excerpt(
            path, r["doc_hash"], r["q_text"] or "", source_root,
            a_text=rec.get("a_text") or "",
            span_start=rec.get("span_start") if isinstance(rec.get("span_start"), int) else None)
        records.append(rec)
    strata = {}
    for rec in records:
        key = f"{rec.get('answer_source') or 'source'}/{rec.get('answer_state') or 'unknown'}"
        strata[key] = strata.get(key, 0) + 1
    by_shape: dict[str, int] = {}
    for rec in records:
        s = rec.get("doc_shape_guess") or "未知"
        by_shape[s] = by_shape.get(s, 0) + 1
    return {"generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "db": str(path), "n": n, "seed": used_seed, "kind": "smoke",
            "smoke_note": SMOKE_NOTE.format(n=n), "strata": strata,
            "strata_by_shape": by_shape, "records": records}


def render_markdown(data: dict) -> str:
    n = data.get("n", len(data.get("records") or []))
    lines = [
        "# refresh 前独立随机抽检工作表（冒烟检查）", "",
        f"- 口径：{data.get('smoke_note') or SMOKE_NOTE.format(n=n)}",
        f"- 抽样：仅 `record_status=active`；按 (doc_shape_guess, answer_source, answer_state) "
        f"分层轮转（形态未回填时退化为后两维）；"
        f"本次分层：{json.dumps(data.get('strata') or {}, ensure_ascii=False)}；"
        f"形态候选（启发式 `doc_shape_guess`，非 gold 标签）："
        f"{json.dumps(data.get('strata_by_shape') or {}, ensure_ascii=False)}",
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
            f"answer_source={r.get('answer_source') or '-'}；"
            f"doc_shape_guess={r.get('doc_shape_guess') or '-'}"
            f"({r.get('doc_shape_confidence') or '-'})", "",
            f"- 原文摘录：{r.get('source_excerpt') or '（无）'}", "",
            "- 复核：[ ] 切题正确　[ ] 答案正确　[ ] 标签正确　备注：", "",
        ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="refresh 前独立随机抽检（只读，冒烟检查）")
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
                      "kind": "smoke", "strata": data["strata"],
                      "strata_by_shape": data["strata_by_shape"],
                      "md": args.md or None, "json": args.json_out or None,
                      "sample_qids": [r["qid"] for r in data["records"]]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
