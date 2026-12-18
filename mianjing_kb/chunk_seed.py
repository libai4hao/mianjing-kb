# -*- coding: utf-8 -*-
"""切题评测 dev 种子文档画像（55 篇 = chunk_regress 23 + 旧 _gold_100 34 − 重合 2）。

只读语料与库，输出仅含 doc_hash / 哈希指纹 / 结构计数 / 形态候选，不含原文或路径：
- 解析 md → `extract.text_of` 文本，冻结 `md_sha256` + `text_sha256`；
- 统计行数、空行、标题数、标题问句数、编号行数、编号问句数、问号数、叙述标记数、答案标记数、
  当前 `chunk_v2` 预测题数；
- 用可解释的启发式给出 `doc_shape_guess`（编号题库 / 标题问答 / 面经清单 / 笔试卷 / 教程叙述）
  与 `doc_shape_confidence`，仅作人工补标候选，不直接当作 gold 标签。

用法：
    kb chunk-seed --out build/chunk_seed_dev.json
    kb chunk-seed --out eval/chunk_gold/dev_seed.json --json
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import chunker, chunk_gold, chunk_regress, extract  # noqa: E402
from mianjing_kb.kb import config, db as kbdb  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
REGRESS_DOCS = REPO_ROOT / "eval" / "chunk_regress" / "docs.txt"
OUT_FILE = REPO_ROOT / "build" / "chunk_seed_dev.json"
RE_NUMBERED = re.compile(r"^\s*(?:#{1,6}\s+)?\d{1,3}\s*[.、．)）]")
RE_NARRATIVE = re.compile(
    r"面试官|然后就|然后面试|接着(?:问|聊|说|又)|问我|问了|跟我说|和我说|聊了|"
    r"又开始|继续问|最后问|首先问|先问|上来就|开场|自我介绍完|问了一下|又问")
RE_ANSWER_MARK = re.compile(r"^\s*(?:答案|解析|参考答案|答)\s*[：:]")


def load_regress_docs(path: Path = REGRESS_DOCS) -> list[str]:
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


def text_features(prod_text: str, n_pred: int) -> dict:
    lines = prod_text.splitlines()
    nonempty = [ln for ln in lines if ln.strip()]
    headings = [ln for ln in nonempty if ln.lstrip().startswith("#")]
    heading_questions = [ln for ln in headings if "?" in ln or "？" in ln]
    numbered = [ln for ln in nonempty
                if not ln.lstrip().startswith("#") and RE_NUMBERED.match(ln)]
    numbered_questions = [ln for ln in numbered if "?" in ln or "？" in ln]
    qmarks = sum(ln.count("?") + ln.count("？") for ln in nonempty)
    narrative = sum(len(RE_NARRATIVE.findall(ln)) for ln in nonempty)
    answer_marks = sum(1 for ln in nonempty if RE_ANSWER_MARK.match(ln))
    ne = len(nonempty)
    return {
        "n_lines": len(lines),
        "n_nonempty": ne,
        "n_pred": n_pred,
        "n_headings": len(headings),
        "n_heading_questions": len(heading_questions),
        "n_numbered": len(numbered),  # 非标题行中的编号行，避免把 `## 1.` 重复计成编号题
        "n_numbered_questions": len(numbered_questions),
        "n_question_marks": qmarks,
        "n_narrative_hits": narrative,
        "n_answer_marks": answer_marks,
        "pred_density": round(n_pred / ne, 4) if ne else 0.0,
        "qmark_density": round(qmarks / ne, 4) if ne else 0.0,
    }


def guess_doc_shape(feat: dict, legacy_source_kind: str = "", category: str = ""
                    ) -> tuple[str, str]:
    """可解释的形态候选：返回 (doc_shape_guess, confidence)。仅供人工补标。"""
    if legacy_source_kind == "exam" or category == "真题":
        return "笔试卷", "high"
    if category == "面经":
        return "面经清单", "high"
    ne = feat.get("n_nonempty") or 0
    qmarks = feat.get("n_question_marks") or 0
    # 只依据原文档结构特征分层；n_pred 仅作诊断字段，不参与形态判定，避免切题器改动
    # 间接改变金标候选的分层结果。
    if ne < 20 and qmarks == 0:
        return "教程叙述", "medium"
    if ne and qmarks / ne < 0.04:
        return "教程叙述", "medium"
    hq = feat.get("n_heading_questions") or 0
    numq = feat.get("n_numbered_questions") or 0
    narr = feat.get("n_narrative_hits") or 0
    if legacy_source_kind == "interview":
        if hq >= 10:
            return "标题问答", "medium"
        if narr >= 10:
            return "面经清单", "medium"
        if numq >= 5:
            return "编号题库", "medium"
        return "面经清单", "low"
    if hq >= 10 and hq >= numq * 0.8:
        return "标题问答", "high"
    if numq >= 5 or qmarks >= 5:
        return "编号题库", "medium"
    if narr >= 10:
        return "面经清单", "medium"
    return "未知", "low"


def profile_seed_docs(conn: sqlite3.Connection, corpus_root: Path,
                      seed_hashes: list[str],
                      legacy_by_doc: dict[str, dict] | None = None,
                      regress_hashes: set[str] | None = None) -> dict:
    """只读生成种子文档画像；md 不可达标 unresolved 并保留在清单里。"""
    legacy_by_doc = legacy_by_doc or {}
    regress_hashes = regress_hashes or set()
    docs: dict[str, dict] = {}
    for dh in sorted(set(seed_hashes)):
        row = conn.execute(
            "SELECT category, collection FROM source_documents WHERE doc_hash=?",
            (dh,)).fetchone()
        category = (row["category"] if row is not None else "") or ""
        legacy = legacy_by_doc.get(dh) or {}
        sources = []
        if dh in regress_hashes:
            sources.append("chunk_regress")
        if legacy:
            sources.append("legacy_gold")
        rec: dict = {
            "doc_hash": dh,
            "seed_sources": sources,
            "legacy_source_kind": legacy.get("source_kind") or "",
            "category": category,
            "split": "dev",
        }
        resolved = chunk_regress.resolve_text(conn, corpus_root, dh)
        prod_text = None
        path = None
        md_hash = None
        if resolved is not None:
            _raw, md_hash, path = resolved
            try:
                prod_text = extract.text_of(path)
            except Exception:
                prod_text = None
        if resolved is None or prod_text is None:
            rec.update({"status": "unresolved", "doc_shape_guess": "未知",
                        "doc_shape_confidence": "low"})
            docs[dh] = rec
            continue
        n_pred = len(chunker.chunk_v2(prod_text).get("items") or [])
        feat = text_features(prod_text, n_pred)
        shape, conf = guess_doc_shape(feat, rec["legacy_source_kind"], category)
        rec.update({
            "status": "ok",
            "md_sha256": md_hash,
            "text_sha256": chunk_gold._digest_text(prod_text),
            "features": feat,
            "doc_shape_guess": shape,
            "doc_shape_confidence": conf,
        })
        docs[dh] = rec

    shapes = collections.Counter(d.get("doc_shape_guess") for d in docs.values())
    confs = collections.Counter(d.get("doc_shape_confidence") for d in docs.values())
    return {
        "schema": 1, "kind": "chunk_seed_dev_profile",
        "created_at": date.today().isoformat(),
        "summary": {
            "docs_total": len(docs),
            "docs_ok": sum(1 for d in docs.values() if d.get("status") == "ok"),
            "docs_unresolved": sum(1 for d in docs.values() if d.get("status") != "ok"),
            "by_shape_guess": dict(sorted(shapes.items())),
            "by_confidence": dict(sorted(confs.items())),
            "note": "doc_shape_guess 为启发式候选，需人工确认后才能作为 gold 标注的 doc_shape",
        },
        "docs": docs,
    }


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="切题评测 dev 种子画像（哈希/特征/形态候选）")
    ap.add_argument("--legacy", default=str(chunk_gold.LEGACY_FILE))
    ap.add_argument("--regress-docs", default=str(REGRESS_DOCS))
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--out", default=str(OUT_FILE))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    legacy_rows = chunk_gold.load_legacy(Path(args.legacy))
    legacy_by_doc: dict[str, dict] = {}
    for r in legacy_rows:
        dh = r.get("doc_hash")
        if dh and dh not in legacy_by_doc:
            legacy_by_doc[dh] = r
    regress = load_regress_docs(Path(args.regress_docs))
    seeds = sorted(set(regress) | set(legacy_by_doc))
    conn = _ro_conn(Path(args.db))
    try:
        data = profile_seed_docs(conn, Path(args.corpus_root), seeds,
                                 legacy_by_doc, set(regress))
    finally:
        conn.close()
    dst = Path(args.out)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(data["summary"], ensure_ascii=False, indent=1))
    else:
        s = data["summary"]
        print(f"[ok] dev 种子画像 {s['docs_total']} 篇（可解析 {s['docs_ok']}，"
              f"unresolved {s['docs_unresolved']}） → {dst}")
        print(f"     shape_guess: {s['by_shape_guess']}")
        print(f"     confidence: {s['by_confidence']}")
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
