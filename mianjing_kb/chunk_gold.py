# -*- coding: utf-8 -*-
"""切题金标：旧 `_gold_100` 迁移到管线文本行号坐标 + 两个口径的评分（docs/40 v2）。

背景（2026-12-16 复核）：
- 旧切题标注 `build/_gold_100.json` 绑在 `qid + span_start/end`（2026-11-20 切题输出）上，
  现库 qid 存活 0/100；但 34 篇文档仍在，98/100 行已自动重锚（另 2 行因 md 不可达 retired）。
- 切题器吃的是 `extract.text_of(md)` 的输出，不是原始 md；坐标统一为 `text_of` 输出文本的
  1-based 行号，并冻结 `md_sha256` + `text_sha256`（文本变了即判 stale，不静默用旧标打分）。
- 边界统一为「区间内最后一个非空内容行」：预测与金标评分前剥掉尾部空行/空白行，并跳过尾部
  页码页脚与水平分割线（如 `-----`）。
- 旧 100 条是从切题输出抽的样本，抽样外预测无法判 FP、抽样外真问题未知：
  `legacy` 模式只报「旧金标起点找回率 + 已锚定答案边界一致率」，**不报 P/R**；
  `gold` 模式（窗口内穷尽标注的文档集）才报起点精确率/召回率/F1、按文档宏平均、按 doc_shape 分组。

用法：
    kb chunk-gold --migrate                     # 旧 _gold_100 → build/chunk_gold_v2.json
    kb chunk-gold --score-legacy [--json]       # 对现行切题器跑 legacy 口径
    kb chunk-gold --score --set <gold.json>     # 对穷尽标注集跑 P/R（必须显式 --set）
"""
from __future__ import annotations

import argparse
import bisect
import collections
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import chunker, chunk_regress, extract  # noqa: E402
from mianjing_kb.kb import config, db as kbdb  # noqa: E402
from mianjing_kb.question_freq import normalize  # noqa: E402

SCHEMA_VERSION = 2
COORDINATE = "text_of"
BOUNDARY = "last_non_empty_content_line"
# text_of 实现的语义版本：改 NFKC/标题剥壳/换行处理时递增（text_sha256 仍是最终钉子）。
EXTRACTOR_VERSION = "text_of-v2"
REPO_ROOT = Path(__file__).resolve().parents[1]
# 旧标注与迁移产物都在仓库本地 build/（.gitignore 已忽略，含语料文本不入库）。
LEGACY_FILE = REPO_ROOT / "build" / "_gold_100.json"
GOLD_FILE = REPO_ROOT / "build" / "chunk_gold_v2.json"
MAX_A_LINES = 400  # 旧答案连续匹配的最大向后行数，防长文档后文重复内容误锚


def _digest_text(text: str) -> str:
    """与 chunk_regress._digest 同格式（4 位一组下划线）的文本指纹，防 11 位数字误触隐私扫描。"""
    return chunk_regress._digest(text.encode("utf-8"))


# 2026-12-22 评审 P1-9：`splitlines()` 除了 `\n` 还会按这些字符断行，而旧 `line_of`
# 只数 `\n`——文本含它们时行号与 `lines` 下标整体错位，金标/影子/工作纸三处坐标系互不一致。
_EXOTIC_BREAKS = "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def exotic_line_breaks(text: str) -> list[str]:
    """文本里会被 splitlines 当断行、但旧口径（只数 `\\n`）不算断行的字符。

    `\r\n` 两种口径都算一次断行，只有**孤立** `\r`（老 Mac 换行 / 部分 PDF 抽取产物）
    才有差异——2026-12-22 复核 P1-3 补上，避免最需要告警的文档反而不告警。
    """
    found = {ch for ch in _EXOTIC_BREAKS if ch in text}
    if "\r" in text.replace("\r\n", ""):
        found.add("\r")
    return sorted(found)


def line_starts(text: str) -> list[int]:
    """每行起始偏移 + 末尾哨兵（与 `chunker._line_starts` 同源：`splitlines(keepends=True)`）。"""
    starts, pos = [], 0
    for ln in text.splitlines(keepends=True):
        starts.append(pos)
        pos += len(ln)
    starts.append(pos)
    return starts


def line_of(text: str, pos: int, starts: list[int] | None = None) -> int:
    """字符偏移 → 1-based 行号（与 `splitlines()` 同一口径）。"""
    st = starts if starts is not None else line_starts(text)
    n_lines = max(1, len(st) - 1)
    i = bisect.bisect_right(st, max(0, int(pos))) - 1
    return max(1, min(i + 1, n_lines))


RE_HRULE = re.compile(r"^[\-–—_=*·\s]{3,}$")


def _is_noise_line(line: str) -> bool:
    """行边界噪声：页脚页码、水平分割线（不是答案内容）。"""
    s = line.strip()
    if not s:
        return True
    return bool(chunker.RE_PAGE.match(s) or RE_HRULE.match(s))


def item_bounds(text: str, lines: list[str], span,
                starts: list[int] | None = None) -> tuple[int, int]:
    """item span（字符偏移，结束不含）→ (起始内容行, 最后非空内容行)，1-based。

    尾部页码/水平分割线不计入答案边界（chunk 的 span 有时带到分隔线，但 a 文本已清洗掉）。
    `lines` 必须是 `text.splitlines()`（行号口径与之对齐）。
    """
    try:
        s, e = int(span[0]), int(span[1])
    except (TypeError, ValueError, IndexError):
        return 1, 1
    st = starts if starts is not None else line_starts(text)
    raw_s = line_of(text, s, st)
    raw_e = line_of(text, max(s, e - 1), st)
    start = raw_s
    for ln in range(raw_s, min(raw_e, len(lines)) + 1):
        if lines[ln - 1].strip():
            start = ln
            break
    end = start
    for ln in range(min(raw_e, len(lines)), start - 1, -1):
        if not _is_noise_line(lines[ln - 1]):
            end = ln
            break
    return start, end


def _line_col(text: str, pos: int, starts: list[int] | None = None) -> tuple[int, int]:
    """字符偏移 → (1-based 行号, 1-based 列号)，行号口径同 `line_of`。"""
    st = starts if starts is not None else line_starts(text)
    p = max(0, int(pos))
    i = bisect.bisect_right(st, p) - 1
    i = max(0, min(i, max(0, len(st) - 2)))
    return i + 1, p - st[i] + 1


def predict_lines(prod_text: str) -> list[dict]:
    """现行切题器在管线文本上的预测（行号 + 起列坐标）。"""
    lines = prod_text.splitlines()
    starts = line_starts(prod_text)
    exotic = exotic_line_breaks(prod_text)
    if exotic:
        print(f"[warn] 文本含 splitlines 额外断行字符 {exotic!r}：行号按 splitlines 口径计，"
              "旧口径（只数 \\n）标注的行号不可直接混用", file=sys.stderr)
    items = chunker.chunk_v2(prod_text).get("items") or []
    out = []
    for it in items:
        span = it.get("span") or (0, 0)
        start, end = item_bounds(prod_text, lines, span, starts)
        try:
            raw_s = int(span[0])
        except (TypeError, ValueError, IndexError):
            raw_s = 0
        raw_line, raw_col = _line_col(prod_text, raw_s, starts)
        if raw_line == start and 1 <= start <= len(lines):
            line_text = lines[start - 1]
            col = raw_col
            while col <= len(line_text) and line_text[col - 1].isspace():
                col += 1
        elif 1 <= start <= len(lines):
            line_text = lines[start - 1]
            col = len(line_text) - len(line_text.lstrip()) + 1
        else:
            col = 1
        out.append({"seq": it.get("seq"), "line_start": start, "col_start": col,
                    "line_end": end, "q": it.get("q") or "",
                    "a_nonempty": bool((it.get("a") or "").strip())})
    return out


def _anchor_in_lines(norm_lines: list[str], norm_q: str, max_anchor: int = 40) -> list[int]:
    """归一题干前缀在行内的候选行号（优先长锚点，逐级缩短）。"""
    for n in (max_anchor, 24, 16, 12):
        anchor = norm_q[:n]
        if len(anchor) < 6:
            continue
        cands = [i + 1 for i, ln in enumerate(norm_lines) if anchor and anchor in ln]
        if cands:
            return cands
    return []


ADJACENT_LINES = 12  # 旧答案必须紧邻题行开头（容忍页码/分割线/空行），防同文后文重复命中


def _find_answer_end(norm_lines: list[str], qs: int, na: str,
                     max_lines: int = MAX_A_LINES) -> tuple[int | None, int | None, str]:
    """在 [qs 行起] 的归一拼接文本中定位旧 a_text，返回 (end_line, start_line, reason)。

    优先整段连续匹配；旧 a_text 与现行文本有页码/OCR 小差异时退回「前缀锚点 + 尾串」：
    - 起点必须距 q 行 ≤ ADJACENT_LINES 行，防同文后文重复句/重复段落误锚；
    - 尾串必须从起点之后开始，结束行即旧答案结束行；
    - 同一前缀有多处临近出现时逐处验证，不因第一处缺尾串就放弃；
    - 整段命中但起点过晚时记录 exact_late，宽松近邻副本必须结束在它之前；
    - 超过 max_lines 未命中或起始过晚 → 人工队列。
    """
    window = min(len(norm_lines), qs - 1 + max_lines) - (qs - 1)
    if window <= 0:
        return None, None, "not_found"
    seg = "".join(norm_lines[qs - 1:qs - 1 + window])
    bounds = []
    acc = 0
    for s in norm_lines[qs - 1:qs - 1 + window]:
        acc += len(s)
        bounds.append(acc)

    def line_at(pos: int) -> int:
        return qs + next(j for j, b in enumerate(bounds) if b > pos)

    exact_late = None
    p = seg.find(na)
    if p >= 0:
        exact_start = line_at(p)
        if exact_start <= qs + ADJACENT_LINES:
            return line_at(p + len(na) - 1), exact_start, "ok"
        exact_late = exact_start
    tail = na[-min(20, max(4, len(na) // 2)):]
    tail_len = len(tail)
    prefix_max = max(4, len(na) - tail_len)
    first_late = exact_late
    first_early = None
    for n in (20, 16, 12, 8, 6, 4):
        if n > prefix_max:
            continue
        prefix = na[:n]
        p2 = seg.find(prefix)
        while p2 >= 0:
            start_line = line_at(p2)
            if start_line > qs + ADJACENT_LINES:
                first_late = first_late or start_line
                break
            first_early = first_early or start_line
            t = seg.find(tail, p2 + n)
            if t >= 0:
                end_line = line_at(t + tail_len - 1)
                if exact_late is None or end_line < exact_late:
                    return end_line, start_line, "ok_loose"
            p2 = seg.find(prefix, p2 + 1)
    if first_late is not None:
        return None, first_late, "late_match"
    if first_early is not None:
        return None, first_early, "tail_not_found"
    return None, None, "not_found"


def migrate_data(conn: sqlite3.Connection, corpus_root: Path, legacy_rows: list[dict],
                 doc_hashes: list[str] | None = None) -> dict:
    """把旧标注行按管线文本重锚成行号金标（只读，不写库）。"""
    by_doc: dict[str, list[dict]] = collections.defaultdict(list)
    for row in legacy_rows:
        by_doc[str(row.get("doc_hash") or "")].append(row)
    targets = doc_hashes if doc_hashes else sorted(by_doc)

    docs: dict[str, dict] = {}
    items_out: list[dict] = []
    for dh in targets:
        rows = by_doc.get(dh) or []
        if not rows:
            continue
        source_kind = next((r.get("source_kind") for r in rows if r.get("source_kind")), "")
        md_rel = next((r.get("md_rel") for r in rows if r.get("md_rel")), "")
        resolved = chunk_regress.resolve_text(conn, corpus_root, dh)
        prod_text = None
        path = None
        if resolved is not None:
            raw_text, md_hash, path = resolved
            try:
                prod_text = extract.text_of(path)
            except Exception:
                prod_text = None
        if resolved is None or prod_text is None:
            docs[dh] = {"source_kind": source_kind, "md_rel": md_rel, "status": "unresolved",
                        "n_old_rows": len(rows)}
            for row in rows:
                items_out.append(_base_item(row, dh, source_kind, status="retired",
                                            reason="md 不可达（superseded/改名/读取失败）"))
            continue

        lines = prod_text.splitlines()
        starts = line_starts(prod_text)
        norm_lines = [normalize(x) for x in lines]
        items = chunker.chunk_v2(prod_text).get("items") or []
        exact_map: dict[str, list[int]] = collections.defaultdict(list)
        for idx, it in enumerate(items):
            exact_map[normalize(it.get("q") or "")].append(idx)

        for row in rows:
            nq = normalize(row.get("q_text") or "")
            na = normalize(row.get("a_text") or "")
            rec = _base_item(row, dh, source_kind, status="", q_anchor=nq[:20],
                             q_anchor_text=(row.get("q_text") or "")[:20],
                             a_tail_anchor=na[-12:] if na else "")
            qs = None
            exact_hits = exact_map.get(nq) or []
            if len(exact_hits) == 1:
                qs, _ = item_bounds(prod_text, lines, items[exact_hits[0]].get("span") or (0, 0),
                                    starts)
                rec["status"] = "exact_unique"
            else:
                cands = _anchor_in_lines(norm_lines, nq)
                if len(cands) == 1:
                    qs = cands[0]
                    rec["status"] = "anchor_unique"
                elif len(cands) > 1:
                    # 旧答案整段连续匹配只在唯一候选后紧邻出现 → 消歧；否则进人工队列。
                    # 优先“整段连续命中”(why=ok)，避免重复附录里的近似正文(ok_loose)抢占。
                    picked, exact_picked = [], []
                    if na:
                        for c in cands:
                            end, _st, why = _find_answer_end(norm_lines, c, na)
                            if end is not None:
                                picked.append((c, end, why))
                                if why == "ok":
                                    exact_picked.append((c, end, why))
                    chosen = exact_picked if len(exact_picked) == 1 else (
                        picked if len(picked) == 1 else [])
                    if len(chosen) == 1:
                        qs, resolved_a_end, why = chosen[0]
                        rec["status"] = "anchor_unique"
                        rec["disambiguated_by"] = (
                            "answer_contiguous" if why == "ok" else "answer_loose")
                        rec["_resolved_a_end"] = resolved_a_end
                        rec["_resolved_a_match"] = "exact" if why == "ok" else "loose"
                    else:
                        rec["status"] = "ambiguous"
                        rec["anchor_candidates"] = cands[:10]
                else:
                    rec["status"] = "manual"
                    rec["reason"] = "anchor_not_found"
            if qs is not None:
                rec["q_line_start"] = qs
                if "_resolved_a_end" in rec:
                    a_end = rec.pop("_resolved_a_end")
                    a_status, a_match = "ok", rec.pop("_resolved_a_match", None)
                else:
                    a_end, a_status, a_match = _resolve_a_end(norm_lines, qs, na)
                rec["a_end_line"] = a_end
                rec["a_status"] = a_status
                if a_match is not None:
                    rec["a_match"] = a_match
            else:
                rec["a_end_line"] = None
                rec["a_status"] = None
                rec["a_match"] = None
            items_out.append(rec)

        docs[dh] = {
            "source_kind": source_kind, "md_rel": md_rel, "status": "ok",
            "md_sha256": md_hash, "text_sha256": _digest_text(prod_text),
            "extractor_version": EXTRACTOR_VERSION, "normalizer_version": config.NORMALIZER_VERSION,
            "n_old_rows": len(rows), "n_lines": len(lines), "n_pred": len(items),
        }

    return {"schema": SCHEMA_VERSION, "annotation_kind": "legacy_migration",
            "coordinate": COORDINATE, "boundary": BOUNDARY,
            "created_at": date.today().isoformat(), "docs": docs, "items": items_out}


def _resolve_a_end(norm_lines: list[str], qs: int, na: str
                   ) -> tuple[int | None, str, str | None]:
    """旧答案尾行重锚：旧 a_text 为空→no_answer；否则按整段/宽松匹配定位。"""
    if not na:
        return None, "no_answer", None
    if len(na) < 10:
        return None, "too_short", None
    end, _start, why = _find_answer_end(norm_lines, qs, na)
    if end is not None:
        return end, "ok", ("exact" if why == "ok" else "loose")
    return None, f"manual_{why}", None


def _base_item(row: dict, dh: str, source_kind: str, *, status: str, **extra) -> dict:
    rec = {
        "sample_id": row.get("sample_id"), "doc_hash": dh, "source_kind": source_kind,
        "md_rel": row.get("md_rel") or "", "status": status,
        "q_verdict": row.get("q_verdict"), "a_verdict": row.get("a_verdict"),
        "quality": row.get("quality"), "decision": row.get("decision"),
    }
    rec.update(extra)
    return rec


def load_legacy(path: Path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("items") or data.get("rows") or []
    if not isinstance(data, list):
        raise ValueError(f"旧标注格式不对（期望 list）：{path}")
    return [r for r in data if isinstance(r, dict)]


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _base_score_row(dh: str, meta: dict) -> dict:
    return {"doc_hash": dh, "source_kind": meta.get("source_kind") or "",
            "doc_shape": meta.get("doc_shape") or meta.get("source_kind") or "",
            "split": meta.get("split") or ""}


def _text_for_doc(conn, corpus_root: Path, dh: str, meta: dict) -> str | None:
    """读管线文本并校验 text_sha256；变了即 stale（返回 None 并标状态）。"""
    resolved = chunk_regress.resolve_text(conn, corpus_root, dh)
    if resolved is None:
        meta["_stale"] = "md_unresolved"
        return None
    _raw, _md_hash, path = resolved
    try:
        prod_text = extract.text_of(path)
    except Exception:
        prod_text = None
    if prod_text is None:
        meta["_stale"] = "text_of_failed"
        return None
    want = meta.get("text_sha256")
    if not want:
        meta["_stale"] = "missing_text_sha256"
        return None
    if _digest_text(prod_text) != want:
        meta["_stale"] = "text_sha256_changed"
        return None
    return prod_text


def _is_valid_legacy_gold(rec: dict) -> bool:
    """legacy 金标有效性：旧判定为 correct/minor 且不是 exclude。"""
    return rec.get("q_verdict") in ("correct", "minor") and rec.get("decision") != "exclude"


def score_legacy(annotation: dict, conn: sqlite3.Connection, corpus_root: Path) -> dict:
    """legacy 口径：只报旧金标起点找回率与已锚定答案边界一致率，不报 P/R。"""
    docs = annotation.get("docs") or {}
    items = annotation.get("items") or []
    gold_by_doc: dict[str, list[dict]] = collections.defaultdict(list)
    for rec in items:
        if rec.get("q_line_start") is not None and rec.get("status") in ("exact_unique", "anchor_unique"):
            gold_by_doc[rec.get("doc_hash")].append(rec)

    per_doc: dict[str, dict] = {}
    tot = collections.Counter()
    for dh in sorted(docs):
        meta = docs[dh]
        base = _base_score_row(dh, meta)
        if meta.get("status") != "ok":
            per_doc[dh] = {**base, "status": meta.get("status") or "unresolved"}
            continue
        work = dict(meta)
        prod_text = _text_for_doc(conn, corpus_root, dh, work)
        if prod_text is None:
            per_doc[dh] = {**base, "status": "stale", "reason": work.get("_stale")}
            tot["docs_stale"] += 1
            continue
        preds = predict_lines(prod_text)
        golds = gold_by_doc.get(dh) or []
        gstarts = collections.Counter(int(r["q_line_start"]) for r in golds)
        pstarts = collections.Counter(p["line_start"] for p in preds)
        matched_starts = gstarts & pstarts
        matched = sum(matched_starts.values())
        valid_golds = [r for r in golds if _is_valid_legacy_gold(r)]
        vgstarts = collections.Counter(int(r["q_line_start"]) for r in valid_golds)
        valid_matched = sum((vgstarts & pstarts).values())
        per_doc[dh] = {**base, "status": "ok", "n_gold": len(golds), "n_pred": len(preds),
                       "matched": matched,
                       "gold_found_rate": round(matched / len(golds), 4) if golds else None,
                       "n_gold_valid": len(valid_golds), "matched_valid": valid_matched,
                       "valid_gold_found_rate": (round(valid_matched / len(valid_golds), 4)
                                                 if valid_golds else None),
                       "precision": None, "recall": None,
                       "note": "legacy 抽样集不能算 P/R；只报有偏的旧金标找回率与边界"}
        for k in ("n_gold", "n_pred", "matched", "n_gold_valid", "matched_valid"):
            tot[k] += per_doc[dh][k]
        tot["docs_scored"] += 1
        # 答案边界：仅统计已自动锚定 a_end 且起点匹配上的题
        pred_end = {}
        for p in preds:
            pred_end.setdefault(p["line_start"], p["line_end"])
        checked = exact = 0
        for r in golds:
            qs = int(r["q_line_start"])
            if r.get("a_end_line") is None or qs not in pred_end:
                continue
            checked += 1
            if pred_end[qs] == int(r["a_end_line"]):
                exact += 1
        per_doc[dh].update({"boundary_checked": checked, "boundary_exact": exact,
                            "boundary_accuracy": round(exact / checked, 4) if checked else None})
        tot["boundary_checked"] += checked
        tot["boundary_exact"] += exact

    return {
        "schema": SCHEMA_VERSION, "mode": "legacy", "coordinate": COORDINATE, "boundary": BOUNDARY,
        "summary": {
            "docs_total": len(docs), "docs_scored": tot["docs_scored"],
            "docs_stale": tot["docs_stale"], "n_gold": tot["n_gold"], "n_pred": tot["n_pred"],
            "matched": tot["matched"],
            "gold_found_rate": round(tot["matched"] / tot["n_gold"], 4) if tot["n_gold"] else None,
            "n_gold_valid": tot["n_gold_valid"], "matched_valid": tot["matched_valid"],
            "valid_gold_found_rate": (round(tot["matched_valid"] / tot["n_gold_valid"], 4)
                                      if tot["n_gold_valid"] else None),
            "boundary_checked": tot["boundary_checked"], "boundary_exact": tot["boundary_exact"],
            "boundary_accuracy": (round(tot["boundary_exact"] / tot["boundary_checked"], 4)
                                  if tot["boundary_checked"] else None),
            "precision": None, "recall": None,
            "note": "legacy 抽样集只报旧金标起点找回率与边界一致率；P/R 须用穷尽标注集（gold 模式）",
        },
        "per_doc": per_doc,
    }


MIGRATION_STATUSES = ("exact_unique", "anchor_unique", "ambiguous", "manual", "retired")


def _is_legacy_migration(annotation: dict) -> bool:
    if annotation.get("annotation_kind") == "legacy_migration":
        return True
    return any(r.get("status") in MIGRATION_STATUSES for r in annotation.get("items") or []
               if isinstance(r, dict))


GOLD_UNIT_TYPES = frozenset({"question", "noise", "context_only", "ignore"})


def _gold_line_int(value, field: str, dh: str) -> int:
    """解析 gold 行号；只接受整数或整数字符串，拒绝 bool、小数和静默截断。"""
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            value = int(value.strip())
        else:
            raise ValueError(f"gold 标注集行列号非法: {dh}: {field} 必须是整数")
    return value


def _gold_window_bounds(meta: dict, dh: str, n_lines: int | None = None) -> tuple[int, int]:
    """校验并返回窗口闭区间；n_lines=None 时只做读文本前的结构校验。"""
    ws_raw = meta.get("window_start_line")
    we_raw = meta.get("window_end_line")
    ws = None if ws_raw is None else _gold_line_int(ws_raw, "window_start_line", dh)
    we = None if we_raw is None else _gold_line_int(we_raw, "window_end_line", dh)
    if ws is not None and ws < 1:
        raise ValueError(f"gold 标注集 window_start_line < 1: {dh}")
    if we is not None and we < 1:
        raise ValueError(f"gold 标注集 window_end_line < 1: {dh}")
    if ws is not None and we is not None and ws > we:
        raise ValueError(f"gold 标注集窗口非法（start > end）: {dh}")
    if n_lines is None:
        return ws, we  # type: ignore[return-value]
    if n_lines == 0:
        if ws is not None or we is not None:
            raise ValueError(f"gold 标注集空文本不能声明非空窗口: {dh}")
        return 0, 0
    ws = 1 if ws is None else ws
    we = n_lines if we is None else we
    if ws > n_lines or we > n_lines:
        raise ValueError(f"gold 标注集窗口超出冻结文本行数 {n_lines}: {dh}")
    if ws > we:
        raise ValueError(f"gold 标注集窗口非法（start > end）: {dh}")
    return ws, we


def _gold_col_opt(rec: dict, dh: str) -> int | None:
    """解析可选的 q_col_start；缺省返回 None，非法/小于 1 直接报错。"""
    raw = rec.get("q_col_start")
    if raw is None:
        return None
    col = _gold_line_int(raw, "q_col_start", dh)
    if col < 1:
        raise ValueError(f"gold 标注集 q_col_start < 1: {dh}:{col}")
    return col


def _is_gold_question_record(rec: dict) -> bool:
    """判断标注行是否为应进入 P/R 的真题；unit_type/is_question 均为必填。

    噪声/上下文/忽略/`decision=exclude` 不进入金标集合；缺字段、非法取值或两字段
    语义冲突一律报错，不再静默按真题处理（避免评分口径被悄悄放宽）。
    """
    dh = rec.get("doc_hash")
    qs = rec.get("q_line_start")
    unit_type = rec.get("unit_type")
    if unit_type is None:
        raise ValueError(f"gold 标注集缺少 unit_type（必填）: {dh}:{qs}")
    if unit_type not in GOLD_UNIT_TYPES:
        raise ValueError(f"gold 标注集 unit_type 非法: {dh}: {unit_type!r}")

    is_question_raw = rec.get("is_question")
    if is_question_raw is None:
        raise ValueError(f"gold 标注集缺少 is_question（必填）: {dh}:{qs}")
    if isinstance(is_question_raw, bool):
        is_question = is_question_raw
    elif isinstance(is_question_raw, int) and is_question_raw in (0, 1):
        is_question = bool(is_question_raw)
    elif isinstance(is_question_raw, str) and is_question_raw.strip() in ("0", "1"):
        is_question = bool(int(is_question_raw.strip()))
    else:
        raise ValueError(f"gold 标注集 is_question 必须是 1/0: {dh}: {is_question_raw!r}")

    if (unit_type == "question") != is_question:
        raise ValueError(f"gold 标注集 unit_type 与 is_question 冲突: {dh}:{qs}")
    if unit_type != "question":
        return False
    if rec.get("decision") == "exclude":
        return False
    return True


def _validate_gold_annotation(docs: dict, by_doc: dict,
                              all_rows: dict | None = None) -> None:
    """gold 标注集基础校验：文档字段、窗口结构、全部行坐标、真题重复起点。

    `all_rows` 含被排除行：坐标与 doc_hash 声明照常校验，只有“计分”才按真题过滤；
    重复起点只在 `by_doc`（真题）内检查，噪声与真题共用起点是合法的。
    """
    rows_by_doc = all_rows if all_rows is not None else by_doc
    for dh in rows_by_doc:
        if dh not in docs:
            raise ValueError(f"gold 标注集引用了未声明的 doc_hash: {dh}")
    for dh, meta in docs.items():
        if not meta.get("doc_shape"):
            raise ValueError(f"gold 标注集文档缺少 doc_shape: {dh}")
        if meta.get("split") not in ("dev", "holdout"):
            raise ValueError(f"gold 标注集 split 必须是 dev/holdout: {dh}")
        _gold_window_bounds(meta, dh)
        for r in rows_by_doc.get(dh) or []:
            qs = _gold_line_int(r["q_line_start"], "q_line_start", dh)
            ae_raw = r.get("a_end_line")
            ae_i = None if ae_raw is None else _gold_line_int(ae_raw, "a_end_line", dh)
            _gold_col_opt(r, dh)
            if qs < 1:
                raise ValueError(f"gold 标注集 q_line_start < 1: {dh}")
            if ae_i is not None and ae_i < qs:
                raise ValueError(f"gold 标注集 a_end_line < q_line_start: {dh}:{qs}")
        seen_plain: set[int] = set()
        seen_cols: set[tuple[int, int]] = set()
        for r in by_doc.get(dh) or []:
            qs = _gold_line_int(r["q_line_start"], "q_line_start", dh)
            col = _gold_col_opt(r, dh)
            if col is None:
                if qs in seen_plain or any(q == qs for q, _c in seen_cols):
                    raise ValueError(f"gold 标注集同一文档 q_line_start 重复: {dh}:{qs}")
                seen_plain.add(qs)
            else:
                if qs in seen_plain or (qs, col) in seen_cols:
                    raise ValueError(
                        f"gold 标注集同一文档起点重复: {dh}:{qs}:{col}")
                seen_cols.add((qs, col))


def score_gold(annotation: dict, conn: sqlite3.Connection, corpus_root: Path) -> dict:
    """gold 口径：窗口内穷尽标注集，报起点 P/R/F1、边界准确率、按文档宏平均与按 doc_shape 分组。"""
    if _is_legacy_migration(annotation):
        raise ValueError("gold 口径需要窗口内穷尽标注集，拒绝旧标注迁移产物（legacy_migration）")
    if annotation.get("partial"):
        raise ValueError("gold 标注集 partial=true（还有未完成文档，仅供试算），不能用于验收评分")
    docs = annotation.get("docs") or {}
    items = annotation.get("items") or []
    by_doc: dict[str, list[dict]] = collections.defaultdict(list)
    all_rows: dict[str, list[dict]] = collections.defaultdict(list)
    for rec in items:
        if not isinstance(rec, dict):
            continue
        dh = rec.get("doc_hash")
        if dh is None or rec.get("q_line_start") is None:
            continue
        all_rows[dh].append(rec)
        if _is_gold_question_record(rec):
            by_doc[dh].append(rec)
    _validate_gold_annotation(docs, by_doc, all_rows)

    per_doc: dict[str, dict] = {}
    shape_acc: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    tot = collections.Counter()
    macro_p: list[float] = []
    macro_r: list[float] = []
    macro_f1s: list[float] = []
    for dh in sorted(docs):
        meta = docs[dh]
        base = _base_score_row(dh, meta)
        if meta.get("status") != "ok":
            per_doc[dh] = {**base, "status": meta.get("status") or "unresolved"}
            continue
        work = dict(meta)
        prod_text = _text_for_doc(conn, corpus_root, dh, work)
        if prod_text is None:
            per_doc[dh] = {**base, "status": "stale", "reason": work.get("_stale")}
            tot["docs_stale"] += 1
            continue
        lines = prod_text.splitlines()
        n_lines = len(lines)
        doc_golds = by_doc.get(dh) or []
        ws, we = _gold_window_bounds(meta, dh, n_lines)
        indexed_golds: list[tuple[dict, int, int | None, int | None]] = []
        for r in doc_golds:
            qs = _gold_line_int(r["q_line_start"], "q_line_start", dh)
            ae_raw = r.get("a_end_line")
            ae = None if ae_raw is None else _gold_line_int(ae_raw, "a_end_line", dh)
            qcol = _gold_col_opt(r, dh)
            if qs > n_lines:
                raise ValueError(
                    f"gold 标注集 q_line_start 超出冻结文本行数 {n_lines}: {dh}:{qs}")
            if ae is not None and ae > n_lines:
                raise ValueError(
                    f"gold 标注集 a_end_line 超出冻结文本行数 {n_lines}: {dh}:{ae}")
            indexed_golds.append((r, qs, ae, qcol))
        preds_all = predict_lines(prod_text) if n_lines else []
        preds = [p for p in preds_all if ws <= p["line_start"] <= we]
        gold_rows = [(r, qs, ae, qcol) for r, qs, ae, qcol in indexed_golds
                     if ws <= qs <= we]
        n_gold_outside_window = len(indexed_golds) - len(gold_rows)
        pred_by_line: dict[int, list[tuple[int, dict]]] = collections.defaultdict(list)
        for idx, p in enumerate(preds):
            pred_by_line[p["line_start"]].append((idx, p))
        used_preds: set[int] = set()
        matched_pairs: list[tuple[dict, int, int | None, int | None, dict]] = []

        def _take_pred(gold_item, require_col: bool):
            _r, qs, _ae, qcol = gold_item
            for idx, p in pred_by_line.get(qs, []):
                if idx in used_preds:
                    continue
                if require_col and p.get("col_start") != qcol:
                    continue
                used_preds.add(idx)
                return p
            return None

        for gold_item in gold_rows:
            if gold_item[3] is None:
                continue
            p = _take_pred(gold_item, True)
            if p is not None:
                matched_pairs.append((*gold_item, p))
        for gold_item in gold_rows:
            if gold_item[3] is not None:
                continue
            p = _take_pred(gold_item, False)
            if p is not None:
                matched_pairs.append((*gold_item, p))
        matched = len(matched_pairs)
        n_pred, n_gold = len(preds), len(gold_rows)
        precision = matched / n_pred if n_pred else None
        recall = matched / n_gold if n_gold else None
        # 全漏/全错/负样本切出伪题都应记 0，只有金标与预测同时为空才不计入
        f1 = 2 * matched / (n_pred + n_gold) if (n_pred + n_gold) else None
        checked = exact = ghost = 0
        for _r, qs, ae, _qcol, p in matched_pairs:
            checked += 1
            if ae is None:
                # 金标无答案：预测也必须无答案；补出幽灵答案计为边界不匹配并单独计数
                if p.get("a_nonempty"):
                    ghost += 1
                else:
                    exact += 1
            elif p.get("a_nonempty") and p["line_end"] == ae:
                exact += 1
        row = {**base, "status": "ok", "window": [ws, we], "n_gold": n_gold, "n_pred": n_pred,
               "matched": matched, "n_gold_outside_window": n_gold_outside_window,
               "precision": round(precision, 4) if precision is not None else None,
               "recall": round(recall, 4) if recall is not None else None,
               "f1": round(f1, 4) if f1 is not None else None,
               "ghost_answer": ghost,
               "boundary_checked": checked, "boundary_exact": exact,
               "boundary_accuracy": round(exact / checked, 4) if checked else None}
        if n_lines == 0:
            row["empty_text"] = True
            tot["docs_empty"] += 1
        per_doc[dh] = row
        tot["docs_scored"] += 1
        tot["gold_outside_window"] += n_gold_outside_window
        for k in ("n_gold", "n_pred", "matched", "ghost_answer",
                  "boundary_checked", "boundary_exact"):
            tot[k] += row[k]
        if precision is not None:
            macro_p.append(precision)
        if recall is not None:
            macro_r.append(recall)
        if f1 is not None:
            macro_f1s.append(f1)
        sk = row["doc_shape"] or "unknown"
        shape_acc[sk]["docs"] += 1
        for k in ("n_gold", "n_pred", "matched", "ghost_answer",
                  "boundary_checked", "boundary_exact"):
            shape_acc[sk][k] += row[k]

    def _pr(m: int, p: int, g: int) -> dict:
        return {"n_gold": g, "n_pred": p, "matched": m,
                "precision": round(m / p, 4) if p else None,
                "recall": round(m / g, 4) if g else None}

    by_shape = {}
    for sk, c in sorted(shape_acc.items()):
        d = _pr(c["matched"], c["n_pred"], c["n_gold"])
        d.update({"docs": c["docs"], "ghost_answer": c["ghost_answer"],
                  "boundary_checked": c["boundary_checked"], "boundary_exact": c["boundary_exact"],
                  "boundary_accuracy": (round(c["boundary_exact"] / c["boundary_checked"], 4)
                                        if c["boundary_checked"] else None)})
        by_shape[sk] = d

    micro = _pr(tot["matched"], tot["n_pred"], tot["n_gold"])
    return {
        "schema": SCHEMA_VERSION, "mode": "gold", "coordinate": COORDINATE, "boundary": BOUNDARY,
        "summary": {
            "docs_total": len(docs), "docs_scored": tot["docs_scored"],
            "docs_stale": tot["docs_stale"], "docs_empty": tot["docs_empty"],
            "gold_outside_window": tot["gold_outside_window"], **micro,
            "ghost_answer": tot["ghost_answer"],
            "macro_precision": round(sum(macro_p) / len(macro_p), 4) if macro_p else None,
            "macro_recall": round(sum(macro_r) / len(macro_r), 4) if macro_r else None,
            "macro_f1": round(sum(macro_f1s) / len(macro_f1s), 4) if macro_f1s else None,
            "boundary_checked": tot["boundary_checked"], "boundary_exact": tot["boundary_exact"],
            "boundary_accuracy": (round(tot["boundary_exact"] / tot["boundary_checked"], 4)
                                  if tot["boundary_checked"] else None),
            "by_doc_shape": by_shape,
        },
        "per_doc": per_doc,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="切题金标：迁移旧标注到管线文本行号 + 评分（docs/40 v2）")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--migrate", action="store_true", help="迁移旧 _gold_100 到行号坐标")
    mode.add_argument("--score-legacy", action="store_true", help="legacy 口径：旧金标找回率 + 边界一致率")
    mode.add_argument("--score", action="store_true", help="gold 口径：穷尽标注集 P/R + 边界")
    ap.add_argument("--legacy", default=str(LEGACY_FILE), help="旧标注 JSON 路径")
    ap.add_argument("--out", default=None,
                    help=f"输出路径（迁移默认 {GOLD_FILE}；评分默认只打印）")
    ap.add_argument("--set", dest="gold_set", default=None,
                    help=f"标注集 JSON（--score 必填穷尽标注集；--score-legacy 默认 {GOLD_FILE}）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--doc-hash", action="append", default=None, help="只处理指定 doc_hash（可重复）")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = ap.parse_args(argv)
    if args.score and not args.gold_set:
        ap.error("--score 必须显式指定 --set <窗口内穷尽标注集 JSON>；不能默认读取旧标注迁移产物")
    corpus_root = Path(args.corpus_root)
    conn = _ro_conn(Path(args.db))
    try:
        if args.migrate:
            legacy = load_legacy(Path(args.legacy))
            out = migrate_data(conn, corpus_root, legacy, args.doc_hash)
            dst = Path(args.out) if args.out else GOLD_FILE
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            st = collections.Counter(r["status"] for r in out["items"])
            ast = collections.Counter(r.get("a_status") for r in out["items"]
                                      if r.get("q_line_start") is not None)
            summary = {"out": str(dst), "docs": len(out["docs"]), "items": len(out["items"]),
                       "status": dict(st), "a_status": dict(ast)}
            print(json.dumps(summary, ensure_ascii=False) if args.json else
                  f"[ok] 迁移 {len(out['items'])} 行 / {len(out['docs'])} 篇 → {dst}\n"
                  f"     status: {dict(st)}\n     a_status: {dict(ast)}")
            return 0
        data = json.loads(Path(args.gold_set or str(GOLD_FILE)).read_text(encoding="utf-8"))
        if args.score_legacy:
            res = score_legacy(data, conn, corpus_root)
        else:
            res = score_gold(data, conn, corpus_root)
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    if args.out:
        dst = Path(args.out)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        s = res["summary"]
        print(f"[{res['mode']}] docs {s['docs_scored']}/{s['docs_total']} (stale {s['docs_stale']})")
        if res["mode"] == "legacy":
            print(f"  n_gold={s['n_gold']} n_pred={s['n_pred']} matched={s['matched']} "
                  f"gold_found_rate={s['gold_found_rate']} "
                  f"valid_gold_found_rate={s['valid_gold_found_rate']} "
                  f"boundary={s['boundary_exact']}/"
                  f"{s['boundary_checked']}={s['boundary_accuracy']}")
        else:
            print(f"  gold={s['n_gold']} pred={s['n_pred']} matched={s['matched']} "
                  f"P={s['precision']} R={s['recall']} macroP={s['macro_precision']} "
                  f"macroR={s['macro_recall']} macroF1={s['macro_f1']} boundary={s['boundary_exact']}/"
                  f"{s['boundary_checked']}={s['boundary_accuracy']}")
            for sk, d in s["by_doc_shape"].items():
                print(f"  - {sk}: {d}")
        if args.out:
            print(f"  → {args.out}")
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
