# -*- coding: utf-8 -*-
"""extract：把语料切成题块落 questions 表（P1-1，chunker v2 产出）。

**单身份（P0-1，2026-11-19）**：题池只认一个文本源——有 md 产物的源文档用 md 正文、
身份仍是源 `doc_hash`；无产物的源才直接抽源文件；孤儿 md 保留自身 `md-mirror:` 身份。
映射由 `kb/mdmap.py` 统一裁决（hash8 精确 > 唯一 stem > 歧义裁决 > 孤儿），
报告落 `build/md_identity_report.json`。不再把"源文件 + md 镜像"同时收进题池。

- md/txt 直接读文件；pdf/docx/doc 走 question_freq.extract；<config.TEXT_MIN_CHARS 字符的空文档记 0 题
- 每题算 q_norm / q_norm_hash / simhash，落 meta/schema/004_questions.sql 的 questions 表
- 频次口径：精确同文直接可用视图 question_freq（见证数 = distinct collection，014 迁移）；
  近重复簇留给 P1-4 report（simhash）
- 状态与产物（Q-3）：开始处理写 `processing`，成功后写 `processed` 并记 `document_products`
  （含 size/mtime，供 `--incremental` 判"没变就跳过"）；失败留 `processing` 作为断点

用法：
    python -m mianjing_kb.extract --limit 20          # 试跑 20 件
    python -m mianjing_kb.extract --stats             # 只看 questions 表分布
    python -m mianjing_kb.extract --plan              # 只看"会抽哪些身份"（不读正文、不写库）
    python -m mianjing_kb.extract --incremental       # 只处理新增/变更文档
    python -m mianjing_kb.extract                     # 全量（幂等：同 doc 覆盖重写）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.kb import config, db, events, hashing, mdmap, paths, products, status, textio, wlock  # noqa: E402
from mianjing_kb.kb.paths import UnsafePath  # noqa: E402
from mianjing_kb.kb.qtext import clean_question_text  # noqa: E402
from mianjing_kb.question_freq import close_word, extract, normalize, simhash  # noqa: E402
from mianjing_kb.chunker import QTYPE_DEFAULT, chunk_v2  # noqa: E402

NOW_FMT = "%Y-%m-%dT%H:%M:%S"
MIN_CHARS = config.TEXT_MIN_CHARS
MIN_NORM = 4
Q_TEXT_MAX = 2000      # 落库题干显示上限；cluster 取题口径复用同一常量，避免两处漂移
A_TEXT_MAX = 20000     # 落库答案显示上限
QLIST_REVIEW_N = 10    # 新命中整篇题单门控的文档：每次最多提示前 N 篇需人工核对切题


_HEAD_LINE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)(\r?\n)?$")
_STRUCT_HEAD = re.compile(
    r"^(?:\d{1,3}[.、)]|问题[一二三四五六七八九十0-9]+|第[一二三四五六七八九十0-9]+题|"
    r"[一二三四五六七八九十]+、)")


def _strip_nonstructural_headings(text: str) -> str:
    """只把"非题目型" markdown 标题去掉 `#`，保留编号题标题。

    chunker 能处理 `## 2. 什么是 UDP`，但整本 PDF 转出的 `# 供服务自动注册…` 这类
    断句标题如果全保留，会被当成标题题，反而把上下文切碎。编号/问题N/一、 这类
    结构性标题原样保留，其余标题只去掉标记、保留正文与空行。
    """
    out, in_fence = [], False
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence:
            m = _HEAD_LINE.match(line)
            if m and not _STRUCT_HEAD.match(m.group(1).strip()):
                out.append(m.group(1) + (m.group(2) or ""))
                continue
        out.append(line)
    return "".join(out)


def text_of(path: Path, *, root: Path | None = None) -> str | None:
    """md/txt 读文件，其余走 question_freq.extract。

    返回 None 表示读取/解析失败；返回 "" 表示成功读到但不足 MIN_CHARS（或空文档）。
    结构性标题（`## 2.`、`问题N`、`一、`）原样保留给 chunker；非题目型的 PDF 断句标题只去
    `#` 标记、保留正文与空行，避免整本 PDF 的章节标题被当成标题题把上下文切碎。

    `root` 显式指定题库根（脚本/离线工具传自己的 `--md-root`）；缺省按
    `config.QUESTION_MD_DIR` 自动判定路径归属。
    """
    if path.suffix.lower() in (".md", ".txt"):
        try:
            # 题干 md 在 QUESTION_MD_DIR 下 → 走句柄级 no-follow 读取（T44 #64）；
            # 其他来源（tmp、探针）没有根可比对，保持旧读法。
            read_root = root if root is not None else (
                config.QUESTION_MD_DIR
                if path.is_relative_to(config.QUESTION_MD_DIR) else None)
            text = textio.read_text(path, root=read_root)
        except (OSError, UnsafePath):
            # 契约是"读取/解析失败返回 None"：给了根而被拒（链接/越界）也算失败，
            # 不能让 UnsafePath 冒到调用方那里变成"整个批次崩掉"。
            return None
    else:
        try:
            # #64 残余③：PDF/DOCX/DOC 的读取点也要带根——源文件在语料根下才按语料口径
            # 校验（外部库/子进程交接前先复制成私有副本）。
            read_root = root if root is not None else (
                config.CORPUS_ROOT if path.is_relative_to(config.CORPUS_ROOT) else None)
            text = extract(path, root=read_root)
        except Exception:  # noqa: BLE001 —— 解析失败由调用方记 error，不冒充空文档
            return None
    text = unicodedata.normalize("NFKC", text or "")
    if len(text.strip()) < MIN_CHARS:
        return ""
    return _strip_nonstructural_headings(text)


def _excluded_rels() -> tuple[set[str], set[str]]:
    """P2-⑤ 排除表：返回 (源文件 rel 集, md 镜像 rel 集)，正反斜杠归一。"""
    if not config.EXCLUSIONS_FILE.exists():
        return set(), set()
    data = json.loads(config.EXCLUSIONS_FILE.read_text(encoding="utf-8"))
    src = {x.get("rel", "").replace("\\", "/") for x in data.get("items", []) if x.get("rel")}
    mds = {x.get("md_rel", "").replace("\\", "/") for x in data.get("items", []) if x.get("md_rel")}
    return src, mds


def _source_rels(conn) -> dict[str, tuple[str, str, str, str]]:
    """doc_hash → (源相对路径, status, 文件名 stem, doc_hash 前 8 位)。

    优先用 DB 的 dir_path/file_name，不靠 relative_to 路径运算（Windows 盘符不一致会退化）。
    """
    out = {}
    for r in conn.execute("SELECT doc_hash, dir_path, file_name, src_path, status "
                          "FROM source_documents"):
        dir_path = (r["dir_path"] or "").replace("\\", "/").strip("/")
        name = r["file_name"] or Path(r["src_path"]).name
        rel = f"{dir_path}/{name}" if dir_path else name
        out[r["doc_hash"]] = (rel, r["status"], Path(name).stem.lower(), r["doc_hash"][:8])
    return out


def _orphan_owned_by_retired_source(rel: str, source_rels: dict) -> bool:
    """孤儿 md 若其实是某条非内容池源的产物，跳过——否则隔离/废弃件会以 md-mirror 复活。"""
    stem = Path(rel).stem
    hit = mdmap.HASH_SUFFIX.search(stem)
    base = mdmap.base_stem(stem).lower()
    for _src_rel, st, fn_stem, prefix in source_rels.values():
        if st in status.INGESTED:
            continue
        if hit and hit.group(1) == prefix:
            return True
        if base == mdmap.base_stem(fn_stem).lower():
            return True
    return False


def doc_pool(conn, md_root: Path | None = None) -> tuple[list[tuple[str, Path]], "mdmap.Mapping"]:
    """(doc_hash, path) 题池 —— **一文档一身份**。

    1. 有 md 产物：用 md 正文，身份 = 源 doc_hash（P0-1 单身份）；
    2. 无产物：抽源文件，身份 = 源 doc_hash；
    3. 孤儿 md（找不到源）：保留 `md-mirror:` 身份单独成池。
    exclusions.json 同时校验源 rel 与 md rel；产物命中时整篇不抽，不回退源文件。
    """
    ex_src, ex_md = _excluded_rels()
    source_rels = _source_rels(conn)
    ing = set(status.INGESTED)
    mapping = mdmap.build(conn, Path(md_root or config.QUESTION_MD_DIR))
    pool: dict[str, Path] = {}

    for doc_hash, (md_rel, p) in mapping.by_doc.items():
        src = source_rels.get(doc_hash)
        # mdmap.build 已按 INGESTED 过滤；这里再兜一层，隔离/废弃/驳回件绝不进池
        if not src or src[1] not in ing:
            continue
        if src[0] in ex_src or md_rel in ex_md:
            continue
        pool[doc_hash] = p

    for r in conn.execute(
            f"SELECT doc_hash, src_path FROM source_documents WHERE status IN {status.sql_in(status.INGESTED)}").fetchall():
        doc_hash = r["doc_hash"]
        if doc_hash in pool:             # 已有产物，源文件不再重复抽
            continue
        # #81：src_path 是台账字符串（可被改/陈旧）——开读前复验：
        # 非链接、解析后仍在语料根内（intake 的源都登记在语料树里）。
        # 越界/链接行跳过并留痕，不静默读语料外正文。
        p = Path(r["src_path"] or "")
        if not r["src_path"] or not p.exists():
            continue
        if paths.is_link(p) or not paths.resolves_inside(config.CORPUS_ROOT, p):
            print(f"[warn] src_path 越界或为链接，跳过: {r['src_path']}", file=sys.stderr)
            continue
        rel = source_rels.get(doc_hash, ("", ""))[0]
        if rel in ex_src:
            continue
        pool[doc_hash] = p

    for mh, (rel, p) in mapping.orphans.items():
        if rel in ex_md:
            continue
        if _orphan_owned_by_retired_source(rel, source_rels):
            continue
        pool.setdefault(mh, p)
    # 按产物路径排序，--limit 试跑可复现（不按 doc_hash 随机切）
    return sorted(pool.items(), key=lambda kv: str(kv[1])), mapping


def write_identity_report(mapping) -> Path:
    """`build/md_identity_report.json`：映射率、歧义、多产物、孤儿——单身份的可审计留痕。"""
    build = Path(config.BUILD_DIR)
    build.mkdir(parents=True, exist_ok=True)
    out = build / "md_identity_report.json"
    out.write_text(json.dumps(mapping.report, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def _product_loc(conn, doc_hash: str, mapping) -> tuple[str | None, str | None, str]:
    """(md_rel, md_hash, text_source)：返回本次成功抽取所用 Markdown 的当前 hash。

    映射同步阶段刻意保留上次成功抽取的 hash 供增量比较，因此不能从台账复用旧值；
    只有本次抽取成功后，才将当前文件 hash 提交为新的成功指纹。
    """
    prod = products.get(conn, doc_hash)
    if doc_hash in mapping.by_doc:
        rel, path = mapping.by_doc[doc_hash]
        return rel, hashing.doc_hash(path, root=config.QUESTION_MD_DIR), "md"
    if doc_hash in mapping.orphans:
        rel, path = mapping.orphans[doc_hash]
        return rel, hashing.doc_hash(path, root=config.QUESTION_MD_DIR), "orphan"
    return None, prod["md_hash"] if prod else None, "source"


def mark_status(conn, doc_hashes: list[str], new_status: str, only_from=status.INGESTED) -> int:
    """批量改 source_documents.status（只动内容池里的行；孤儿 md 没有台账行，自然跳过）。"""
    n = 0
    for i in range(0, len(doc_hashes), 500):
        part = doc_hashes[i:i + 500]
        cur = conn.execute(
            f"UPDATE source_documents SET status=? WHERE doc_hash IN ({','.join('?' * len(part))}) "
            f"AND status IN {status.sql_in(only_from)}", [new_status, *part])
        n += cur.rowcount
    return n


def purge_orphans(conn, pool_keys: set[str], *, allow_state_loss: bool = False,
                  snapshot_state: bool = False, loss_report: dict | None = None) -> int:
    """清理孤儿题行；不可重建数据未被显式授权丢弃时整批拒绝。"""
    stale = [r[0] for r in conn.execute("SELECT DISTINCT doc_hash FROM questions").fetchall()
             if r[0] not in pool_keys]
    stale_docs = set(stale)
    reset_docs = []
    reset_qids = []
    reset_fields: dict[str, list[int]] = {}
    for doc_hash in stale:
        report = {}
        _prepare_rows_preserving_state(
            conn, doc_hash, [], allow_state_loss=allow_state_loss,
            snapshot_state=snapshot_state, loss_report=report, removing_docs=stale_docs)
        if not report.get("recomputable_state_count"):
            continue
        qids = report["recomputable_state_qids"]
        fields = report["recomputable_state_fields"]
        reset_docs.append({"doc_hash": doc_hash, "count": len(qids),
                           "qids": qids, "fields": fields})
        reset_qids.extend(qids)
        for field, field_qids in fields.items():
            reset_fields.setdefault(field, []).extend(field_qids)
    if loss_report is not None:
        loss_report.update({"recomputable_state_qids": reset_qids,
                            "recomputable_state_count": len(reset_qids),
                            "recomputable_state_fields": reset_fields,
                            "recomputable_state_docs": reset_docs})
    removed = 0
    for i in range(0, len(stale), 500):
        chunk = stale[i:i + 500]
        conn.execute(f"DELETE FROM questions WHERE doc_hash IN ({','.join('?' * len(chunk))})", chunk)
        removed += len(chunk)
    return removed


def _signed64(v: int) -> int:
    """simhash 为无符号 64 位，SQLite INTEGER 是有符号——转二补码。"""
    return v - (1 << 64) if v >= (1 << 63) else v


def _rows_from_text(doc_hash: str, text: str, stats: dict | None = None) -> list[dict]:
    rows = []
    v2 = chunk_v2(text)
    if stats is not None:
        stats["qlist_mode"] = int(bool(v2.get("qlist_mode")))
    for it in v2["items"]:
        raw_q = it["q"]
        # 身份必须能由落库的 q_text 复现：qsalvage._identity 与 migrate_norm._plan_questions
        # 都按已清洗的 q_text 重算 q_norm/q_norm_hash，extract 再按 chunker 原串算，两侧
        # 在 chunker 的 q 带题号（`9：`、`**81、`）时分叉——实测 51521 题里 316 题（0.61%）
        # 跨文档同题去重失效、label_facts 重挂落空。clean_question_text 对已清洗文本幂等，
        # 所以这里洗一次与那两侧完全对齐。
        qn = normalize(clean_question_text(raw_q))
        if len(qn) < MIN_NORM:
            if stats is not None:
                stats["dropped_short_norm"] += 1
            continue
        q_norm_hash = hashlib.sha256(qn.encode("utf-8")).hexdigest()[:16]
        q_text = clean_question_text(raw_q)
        a_text = it["a"]
        if stats is not None:
            if len(q_text) > Q_TEXT_MAX:
                stats["truncated_q"] += 1
            if len(a_text) > A_TEXT_MAX:
                stats["truncated_a"] += 1
        rows.append({
            "doc_hash": doc_hash,
            "seq": it["seq"],
            "q_text": q_text[:Q_TEXT_MAX],   # 只洗显示文本，a_text 不动
            "a_text": a_text[:A_TEXT_MAX],
            "span_start": it["span"][0],
            "span_end": it["span"][1],
            "qtype": it["qtype"],
            "conf": it["conf"],
            # 不截断：hash 是按完整 qn 算的，截断后 q_norm 就再也复现不出 q_norm_hash
            # （实测 9 题超 500 字符，qsalvage / migrate_norm / 审计对它们全部失配）。
            "q_norm": qn,
            "q_norm_hash": q_norm_hash,
            "q_key": f"{doc_hash}:{q_norm_hash}",
            "simhash": _signed64(simhash(qn)),
            "extracted_at": datetime.now().strftime(NOW_FMT),
        })
    # 同 q_key 只留答案最长的一条（并列取先出现的 seq）；顺序按 seq 保持题号稳定。
    keep: dict[str, dict] = {}
    for r in rows:
        old = keep.get(r["q_key"])
        if old is None:
            keep[r["q_key"]] = r
        elif len(r["a_text"]) > len(old["a_text"]):
            keep[r["q_key"]] = r
            if stats is not None:
                stats["dropped_dup_qkey"] += 1
        elif stats is not None:
            stats["dropped_dup_qkey"] += 1
    return sorted(keep.values(), key=lambda r: r["seq"])


def _new_stats() -> dict:
    # qlist_mode 是文档级门控命中标记（整篇题单）：进 audit 供 extract 记录事件/告警；
    # 其余四项是静默丢弃/截断计数，两者都在 audit_totals 里聚合。
    return {"dropped_short_norm": 0, "dropped_dup_qkey": 0,
            "truncated_q": 0, "truncated_a": 0, "qlist_mode": 0}


def extract_doc_audit(doc_hash: str, path: Path) -> dict:
    """单文档抽取 + 静默丢弃/截断留痕。

    `extract_doc_status` 只返回留下的行，脚本与 CI 看不到被丢掉的部分（实测全量 51521
    items：613 条归一后不足 MIN_NORM、1572 条同文档 q_key 重复、75 条答案被截到 20000
    字符）。这里把这些计数一并给出。
    """
    stats = _new_stats()
    text = text_of(path)
    if text is None:
        return {"status": "read_error", "rows": [], **stats}
    if not text:
        return {"status": "empty", "rows": [], **stats}
    rows = _rows_from_text(doc_hash, text, stats)
    return {"status": "ok" if rows else "no_questions", "rows": rows, **stats}


def extract_doc_status(doc_hash: str, path: Path) -> tuple[list[dict], str]:
    """返回 (rows, status)。status = ok / empty / no_questions / read_error。"""
    audit = extract_doc_audit(doc_hash, path)
    return audit["rows"], audit["status"]


def extract_doc(doc_hash: str, path: Path) -> list[dict]:
    """单文档 → questions 行列表（不落库）。

    T29：q_key=(doc_hash,q_norm_hash) 是跨库稳定键；同一文档内同题重复（chunker
    重复产出）先按"答案最长"保留一条，保证 q_key 唯一。
    """
    rows, _status = extract_doc_status(doc_hash, path)
    return rows


class StateLossError(RuntimeError):
    """重抽或孤儿清理会丢弃无法对齐的已治理数据。"""

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.details = details or {}


def _prepare_rows_preserving_state(conn, doc_hash: str, rows: list[dict], *,
                                   allow_state_loss: bool = False,
                                   snapshot_state: bool = False,
                                   loss_report: dict | None = None,
                                   removing_docs: set[str] | None = None) -> list[dict]:
    columns = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    answer_cols = tuple(c for c in (
        "a_text", "answer_state", "answer_source", "answer_model", "answered_at"
    ) if c in columns)
    label_cols = tuple(c for c in (
        "topic", "qtype", "difficulty", "tags", "position", "quality", "canonical_q"
    ) if c in columns)
    tracked = answer_cols + label_cols
    # 034 起的人工/迁移结论列：软退役（retired）与排除（excluded）必须随重抽继承。
    # 旧实现既不读也不写这一列，新行落库时吃 DB 默认 'active'——`retire_questions`
    # 与 `answer_backfill --reject` 的结论会被一次重抽静默复活，重新进
    # canonical / question_freq / 检索库。
    # 刻意不放进 `tracked`：同 hash 多行只在治理字段冲突时才阻断，record_status
    # 不一致时不新增 StateLossError 分支，而是按最保守状态继承
    # （retired > excluded > 其余，复核 P1-6），并把冲突记进 loss_report.status_conflicts。
    status_cols = tuple(c for c in ("record_status",) if c in columns)
    # q_text 必须一起读：T43 的库内快照靠它跟新题做「包含 / 相似度」匹配，
    # 只存 hash 的话 hash 一变就再也挂不回去（快照等于白存）。
    select_cols = ["qid", "q_norm_hash", "q_text", *tracked, *status_cols]
    # 补漏导入行（source_batch 非空，如 mjrepair-fill）重抽时由 store 保留/转正，
    # 不参与"旧行被替换、治理数据丢失"的判定。
    supp_filter = (" AND COALESCE(source_batch,'')=''"
                   if "source_batch" in columns else "")
    old_rows = [dict(zip(select_cols, row)) for row in conn.execute(
        f"SELECT {','.join(select_cols)} FROM questions "
        f"WHERE doc_hash=?{supp_filter} ORDER BY qid", (doc_hash,)
    ).fetchall()]
    new_rows = [dict(r) for r in rows]

    def present(value) -> bool:
        """治理字段（JSON 数组类）非空判定：字面 [] 是空数组哨兵。"""
        if value is None:
            return False
        return str(value).strip() not in ("", "[]")

    def present_scalar(value) -> bool:
        """#24：标量文本（答案/模型名）非空判定——字面 "[]" 是合法内容，不是空。

        答案 "[]" 或模型名 "[]" 不得被当成空值而丢弃/覆盖。
        """
        if value is None:
            return False
        return str(value).strip() != ""

    def has_provenance(old: dict) -> bool:
        return any(present_scalar(old.get(c)) for c in ("answer_source", "answer_model"))

    def governed(old: dict) -> bool:
        if has_provenance(old):
            return True
        if any(present(old.get(c)) for c in label_cols if c != "qtype"):
            return True
        return old.get("qtype") not in (None, "", QTYPE_DEFAULT)

    def recomputable_fields(old: dict) -> list[str]:
        fields = []
        if "answer_state" in columns and present(old.get("answer_state")):
            fields.append("answer_state")
        if "answered_at" in columns and present(old.get("answered_at")):
            fields.append("answered_at")
        return fields

    hash_counts = Counter(str(r.get("q_norm_hash") or "") for r in new_rows)
    new_hashes = set(hash_counts) - {""}
    duplicates = sorted(h for h, count in hash_counts.items() if h and count > 1)
    if duplicates:
        raise StateLossError(
            f"重抽 {doc_hash} 的新结果包含重复 q_norm_hash={duplicates[0]}；当前文档未被替换。",
            details={"doc_hash": doc_hash, "reason": "duplicate_new_hash",
                     "q_norm_hashes": duplicates})

    old_by_hash: dict[str, list[dict]] = {}
    unmatched_qids = []
    provenance_qids = []
    recomputable_state_qids = []
    recomputable_state_fields: dict[str, list[int]] = {}
    for old in old_rows:
        h = str(old.get("q_norm_hash") or "")
        if h and h in new_hashes:
            old_by_hash.setdefault(h, []).append(old)
        elif governed(old):
            unmatched_qids.append(old.get("qid"))
            if has_provenance(old):
                provenance_qids.append(old.get("qid"))
        else:
            fields = recomputable_fields(old)
            if fields:
                recomputable_state_qids.append(old.get("qid"))
                for field in fields:
                    recomputable_state_fields.setdefault(field, []).append(old.get("qid"))

    excluded_docs = set(removing_docs or ())
    excluded_docs.add(doc_hash)
    lost_fact_hashes = []
    if "label_facts" in {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}:
        for row in conn.execute(
            "SELECT DISTINCT lf.q_norm_hash FROM label_facts lf "
            "JOIN questions q ON q.q_norm_hash=lf.q_norm_hash WHERE q.doc_hash=?", (doc_hash,)
        ):
            h = str(row[0] or "")
            if h and h not in new_hashes:
                refs = conn.execute(
                    "SELECT DISTINCT doc_hash FROM questions WHERE q_norm_hash=?", (h,))
                if not any(str(r[0] or "") not in excluded_docs for r in refs):
                    lost_fact_hashes.append(h)

    loss = {"doc_hash": doc_hash, "reason": "unmatched_governed_questions",
            "qids": unmatched_qids, "count": len(unmatched_qids),
            "provenance_qids": provenance_qids, "provenance_count": len(provenance_qids),
            "lost_fact_hashes": lost_fact_hashes, "lost_fact_count": len(lost_fact_hashes),
            "recomputable_state_qids": recomputable_state_qids,
            "recomputable_state_count": len(recomputable_state_qids),
            "recomputable_state_fields": recomputable_state_fields}
    # T43 方案 A：显式 `snapshot_state` 时，拦截从"禁止替换"降级为"先落快照、可重算重挂"。
    # 只覆盖**题目行上的治理字段**（标签/补答溯源）；`label_facts` 失去最后引用仍照旧阻断
    # ——那类要靠 `batch_label --mark-orphan-facts-apply` 处置，不在本机制的承诺范围内。
    # 默认不开：这是改变"重抽必须人工确认"契约的行为开关，由调用方显式选择。
    snapshotted = 0
    if snapshot_state and unmatched_qids:
        try:
            from mianjing_kb import remap_state as _rs
        except ImportError:            # 极端裁剪环境：维持原 fail-closed
            _rs = None
        if _rs is None or not _rs.has_snapshot_table(conn):
            raise StateLossError(
                f"重抽 {doc_hash} 要求先落治理字段快照，但本库没有 governed_snapshots"
                "（迁移 025 未应用）。请先升级库或去掉 --snapshot-state。",
                details={**loss, "reason": "snapshot_table_missing"})
        wanted = set(unmatched_qids)
        snapshotted = _rs.capture(
            conn, doc_hash, [r for r in old_rows if r.get("qid") in wanted])
    loss["state_snapshotted"] = snapshotted
    if loss_report is not None:
        loss_report.update(loss)
    if lost_fact_hashes and not allow_state_loss:
        sample_hashes = ",".join(lost_fact_hashes[:5]) or "-"
        raise StateLossError(
            f"重抽 {doc_hash} 将失去最后引用的 label_facts {len(lost_fact_hashes)} 条 "
            f"(hash={sample_hashes})。事实行不在题目行上，快照机制覆盖不到；先确认可丢，"
            "或改用 batch_label --mark-orphan-facts-apply 保留。当前文档未被替换。",
            details=loss)
    if unmatched_qids and not allow_state_loss and snapshotted < len(unmatched_qids):
        sample_qids = ",".join(str(x) for x in unmatched_qids[:10]) or "-"
        raise StateLossError(
            f"重抽 {doc_hash} 将丢失已治理数据：未匹配题目 {len(unmatched_qids)} 条 "
            f"(qid={sample_qids})，已落快照 {snapshotted} 条。先核对 chunker/题干变化；"
            "确认接受丢失后显式加 --allow-state-loss。当前文档未被替换。", details=loss)
    if snapshotted:
        loss["state_snapshot_note"] = (
            f"{snapshotted} 条已落 governed_snapshots；替换后跑 "
            "`remap_state --db <kb> --reattach --apply` 挂回")
        if loss_report is not None:          # 放行路径也要把"该重挂"这句话带出去
            loss_report["state_snapshot_note"] = loss["state_snapshot_note"]

    for h, matches in old_by_hash.items():
        signatures = {tuple(str(r.get(c) or "") for c in tracked) for r in matches}
        if len(signatures) > 1:
            qids = [r.get("qid") for r in matches]
            raise StateLossError(
                f"重抽 {doc_hash} 的 q_norm_hash={h} 对应多条旧记录且治理字段冲突；"
                "请先人工处理重复题，当前文档未被替换。",
                details={"doc_hash": doc_hash, "reason": "conflicting_duplicate_hash",
                         "q_norm_hash": h, "qids": qids})

    old_by_hash_one = {h: matches[0] for h, matches in old_by_hash.items()}
    # 2026-12-22 复核 P1-6：同 hash 多行的 record_status 不一致时，不能按 qid 大小静默取
    # 一条（等于随机"复活退役题"或"把有效题静默退役"）——取最保守的那个
    # （retired > excluded > 其余），并把冲突与继承量写进 loss_report 供审计。
    status_by_hash: dict[str, str] = {}
    status_conflicts: dict[str, list[str]] = {}
    if status_cols:
        for h, matches in old_by_hash.items():
            vals = sorted({str(r.get("record_status") or "").strip() for r in matches} - {""})
            if not vals:
                continue
            if len(vals) > 1:
                status_conflicts[h] = vals
            status_by_hash[h] = next((s for s in ("retired", "excluded") if s in vals), vals[0])
    inherited_status: Counter = Counter()
    for row in new_rows:
        for col in tracked:
            row.setdefault(col, "" if col == "answer_source" else None)
        for col in status_cols:
            # 新行默认 active（与 034 的列默认值同口径）；有旧行时在下面按 hash 继承。
            # 用 `or "active"` 而不是 setdefault：调用方显式传 None 时 setdefault 不会覆盖，
            # INSERT 会撞 `record_status TEXT NOT NULL`。
            row[col] = row.get(col) or "active"
        old = old_by_hash_one.get(str(row.get("q_norm_hash") or ""))
        if old is None:
            # 新行没有旧值可继承：答案有无按 a_text 实际内容定标，**不留 NULL**。
            # 旧实现直接 continue，于是"全新行 + 空答案"三种状态都不写，`answer_state`
            # 停在 NULL，跟"未知"不可区分，下游按它过滤无答案题时过滤不到（docs/70 §七）。
            # 判定与 G10 同口径：`present_scalar` 走 strip()，`"\n\n"` 这类空白算空。
            if "answer_state" in columns and not present_scalar(row.get("answer_state")):
                row["answer_state"] = "ok" if present_scalar(row.get("a_text")) else "missing"
            continue
        if not present_scalar(row.get("a_text")):
            row["a_text"] = old.get("a_text")
            for col in answer_cols:
                if col != "a_text":
                    row[col] = old.get(col)
        elif "answer_state" in columns:
            # 人工结论优先：`rejected` / `toc_noise` 是人的判定（034 不变式要求它们的
            # record_status 不得为 active），源文这次切出了答案也不代表判定被推翻，
            # 重抽不得把结论翻回 ok（与 apply_answer_overlays 的 rejected 保护同向）。
            # 必须显式继承：新行默认 answer_state 是 None，不写就会留下 NULL。
            prev_state = str(old.get("answer_state") or "").strip()
            row["answer_state"] = prev_state if prev_state in ("rejected", "toc_noise") else "ok"
        if status_cols:
            prev = status_by_hash.get(str(row.get("q_norm_hash") or ""))
            if prev:
                for col in status_cols:
                    row[col] = prev
                if prev != "active":
                    inherited_status[prev] += 1
        for col in label_cols:
            if col == "qtype":
                # M2：`八股` 是抽取默认值，不是治理证据（与 governed() 同口径）。
                # 旧实现按"非空"就继承，等于用默认值覆盖 chunker 新判的类型——
                # 重切后题型分布永久停在"八股"，看着像没变，其实是假继承。
                if old.get(col) in (None, "", QTYPE_DEFAULT):
                    continue
            elif not present(old.get(col)):
                continue
            row[col] = old.get(col)

    if loss_report is not None and status_cols:
        # 2026-12-22 复核 P2-1：继承是"只补不复活"——把被继承的非 active 状态与冲突
        # 写进报告，运维能看见"这次重抽有多少题保持在退役/排除态"，而不是静默发生。
        loss_report["record_status_conflicts"] = status_conflicts
        loss_report["record_status_inherited"] = dict(inherited_status)

    if new_rows:
        keys = set(new_rows[0])
        if any(set(r) != keys for r in new_rows[1:]):
            raise ValueError("rows 的列集合必须一致")
    return new_rows


def apply_answer_overlays(conn, doc_hash: str | None = None) -> int:
    """把 `answer_overlay`（人工择优合并的答案）按稳定身份 `q_key` 套回 questions。

    2026-12-16 外部复核 P0-1：`store` 的重抽规则是"新源答案非空则以源文为准"，
    P12 Tier B 退役时人工合并进保留方的更完整答案会被源文静默退回截断版。
    覆盖表以 q_key 为键（跨重抽稳定），写在 `store` 插完新行、重挂 label_facts 之后。
    表不存在（未迁移 032 的旧库）直接跳过。
    """
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "answer_overlay" not in tables:
        return 0
    cols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    set_clause = ("a_text=(SELECT ao.a_text FROM answer_overlay ao "
                  "WHERE ao.q_key=questions.q_key)")
    where = "q_key IN (SELECT q_key FROM answer_overlay WHERE COALESCE(a_text,'')<>'')"
    if "answer_state" in cols:
        set_clause += ", answer_state='ok'"
        # 人工结论不是空白：`rejected` / `toc_noise` 的题不套覆盖表，否则重抽会把结论翻回 ok
        # （2026-12-22 复核 P2-2：原先只挡 rejected，toc_noise 会被覆盖表翻回 ok）
        where += " AND COALESCE(answer_state,'') NOT IN ('rejected','toc_noise')"
    if "record_status" in cols:
        # 同理：排除（excluded）/软退役（retired）的题不套覆盖表——覆盖表只补答案，
        # 不该把人工结论或退役态复活成可检索的 active 题（否则 answer_state 变 ok、
        # record_status 仍是 excluded，正好落进 `reconcile_record_status` 要抓的不一致）。
        where += " AND COALESCE(record_status,'active') NOT IN ('excluded','retired')"
    params: tuple = ()
    if doc_hash is not None:
        where += " AND doc_hash=?"
        params = (doc_hash,)
    cur = conn.execute(f"UPDATE questions SET {set_clause} WHERE {where}", params)
    return cur.rowcount


def store(conn, doc_hash: str, rows: list[dict], *, allow_state_loss: bool = False,
          snapshot_state: bool = False, loss_report: dict | None = None) -> int:
    """按稳定题干 hash 继承答案和治理字段，再替换该文档的题目。

    补漏导入行（`questions.source_batch` 非空，如 `mjrepair-fill`）重抽时保留：
    - 新抽取结果里出现同 `q_norm_hash` 的题 → 补充行被转正覆盖，删除补充行；
    - 其余补充行原样保留，seq 顺延到新题之后（避开 `UNIQUE(doc_hash, seq)`）。
    这样主库重抽不会再把补充题一笔勾销（旧实现 `DELETE ... WHERE doc_hash=?` 全删）。
    """
    rows = _prepare_rows_preserving_state(
        conn, doc_hash, rows, allow_state_loss=allow_state_loss,
        snapshot_state=snapshot_state, loss_report=loss_report)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    supplement: list[dict] = []
    if "source_batch" in columns:
        supplement = [dict(r) for r in conn.execute(
            "SELECT qid, q_norm_hash, seq FROM questions WHERE doc_hash=? "
            "AND COALESCE(source_batch,'')<>'' ORDER BY seq, qid", (doc_hash,)).fetchall()]
        conn.execute(
            "DELETE FROM questions WHERE doc_hash=? AND COALESCE(source_batch,'')=''",
            (doc_hash,))
    else:                                          # 未迁移 031 的老库：退回旧行为
        conn.execute("DELETE FROM questions WHERE doc_hash=?", (doc_hash,))
    if rows and supplement:
        new_hashes = {str(r.get("q_norm_hash") or "") for r in rows} - {""}
        kept = []
        for s in supplement:
            if str(s.get("q_norm_hash") or "") in new_hashes:
                conn.execute("DELETE FROM questions WHERE qid=?", (s["qid"],))
            else:
                kept.append(s)
        if kept:
            max_seq = max(int(r.get("seq") or 0) for r in rows)
            old_max = max(int(s.get("seq") or 0) for s in kept)
            # 两段式改 seq：直接改成 max_seq+i 可能撞上另一条补充行的旧 seq
            temp_base = max(max_seq, old_max) + len(kept) + 1
            for offset, s in enumerate(kept, 1):
                conn.execute("UPDATE questions SET seq=? WHERE qid=?",
                             (temp_base + offset, s["qid"]))
            for offset, s in enumerate(kept, 1):
                conn.execute("UPDATE questions SET seq=? WHERE qid=?",
                             (max_seq + offset, s["qid"]))
    if rows:
        cols = ",".join(rows[0])
        ph = ",".join("?" for _ in rows[0])
        conn.executemany(
            f"INSERT INTO questions ({cols}) VALUES ({ph})",
            [[r[c] for c in rows[0]] for r in rows],
        )
    cur = conn.execute(
        "UPDATE questions SET "
        " topic=COALESCE(NULLIF((SELECT lf.topic FROM label_facts lf "
        "                        WHERE lf.q_norm_hash=questions.q_norm_hash), ''), topic), "
        # 四个字段同一口径：label_facts 里的空串/空数组等于"没打这个字段"，
        # 不能覆盖题目上已有的治理值（只补 topic 的行会把 qtype 抹成 ''）。
        " qtype=COALESCE(NULLIF((SELECT lf.qtype FROM label_facts lf "
        "                       WHERE lf.q_norm_hash=questions.q_norm_hash), ''), qtype), "
        " difficulty=COALESCE(NULLIF((SELECT lf.difficulty FROM label_facts lf "
        "                           WHERE lf.q_norm_hash=questions.q_norm_hash), ''), "
        "                    difficulty), "
        " tags=COALESCE(NULLIF((SELECT lf.tags FROM label_facts lf "
        "                        WHERE lf.q_norm_hash=questions.q_norm_hash), '[]'), tags) "
        "WHERE doc_hash=? AND q_norm_hash IN (SELECT q_norm_hash FROM label_facts)", (doc_hash,))
    apply_answer_overlays(conn, doc_hash)
    return cur.rowcount


def _gate_statuses(conn) -> tuple[dict, dict, dict]:
    """source_documents.gate_result + gate_results 最新 verdict/md_hash，供 T30 前置过滤。

    md_hash（020 迁移）绑定判定时那份 md 字节：--require-gate 时按当前文件 sha256
    比对，内容已变而门禁未重跑的 pass 按 stale_pass 拒抽（审计候选 #27）。
    """
    src = {r["doc_hash"]: r["gate_result"] for r in conn.execute(
        "SELECT doc_hash, gate_result FROM source_documents "
        "WHERE gate_result IS NOT NULL AND gate_result <> ''")}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(gate_results)")}
    hash_col = ", md_hash" if "md_hash" in cols else ""
    latest, hashes = {}, {}
    for r in conn.execute("SELECT doc_hash, verdict, checked_at" + hash_col +
                          " FROM gate_results WHERE doc_hash IS NOT NULL ORDER BY checked_at"):
        latest[r["doc_hash"]] = r["verdict"]
        if "md_hash" in cols and r["md_hash"]:
            hashes[r["doc_hash"]] = r["md_hash"]
    return src, latest, hashes


def _filter_by_gate(pool, statuses, require_gate: bool):
    """T30：只放行 pass；review/fail 记原因跳过。--require-gate 时无台账也跳过。

    --require-gate 追加新鲜度校验（#27）：pass 必须绑定当前 md 内容哈希；
    历史行无 md_hash、或文件读不出/内容已变 → stale_pass，先重跑 gate --audit。
    """
    src, latest, hashes = statuses
    kept, skipped = [], {}
    for doc_hash, p in pool:
        gate = src.get(doc_hash) or latest.get(doc_hash)
        if gate and gate != "pass":
            skipped[gate] = skipped.get(gate, 0) + 1
            continue
        if not gate and require_gate:
            skipped["ungated"] = skipped.get("ungated", 0) + 1
            continue
        if gate == "pass" and require_gate:
            bound = hashes.get(doc_hash)
            try:
                current = hashing.sha256_file(p, root=config.QUESTION_MD_DIR if p.is_relative_to(config.QUESTION_MD_DIR) else None)
            except OSError:
                current = None
            if not bound or current != bound:
                skipped["stale_pass"] = skipped.get("stale_pass", 0) + 1
                continue
        kept.append((doc_hash, p))
    return kept, skipped


def _read_doc_list(path: str) -> set[str]:
    """定向补切清单：每行一个 doc_hash，空行与 # 注释忽略。"""
    out: set[str] = set()
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.add(s)
    return out


def _empty_doc_list_result(args) -> int:
    print(json.dumps({
        "docs": 0, "pool_after_gate": 0, "skipped_gate": {},
        "doc_list_no_match": True,
        "doc_list_missing_hashes": [],
        "doc_list_gate_skipped": [],
        "skipped_doc_list_missing": 0,
        "dry_run": bool(args.dry_run), "plan": bool(args.plan), "report": None,
    }, ensure_ascii=False, indent=1))
    return 2


def _docs_with_answer_provenance(conn, doc_hashes: list[str]) -> set[str]:
    """题里带模型答案或补答溯源的文档，供只读计划展示风险面。"""
    columns = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    tracked = [c for c in ("answer_source", "answer_model") if c in columns]
    if not tracked:
        return set()
    guard = " OR ".join(f"COALESCE({c},'')<>''" for c in tracked)
    out: set[str] = set()
    for i in range(0, len(doc_hashes), 500):
        part = doc_hashes[i:i + 500]
        out.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT doc_hash FROM questions WHERE doc_hash IN ({','.join('?' * len(part))}) "
            f"AND ({guard})", part))
    return out


def _count_lost_label_facts(conn) -> int:
    """打标已无对应题的条数（"重切后真正丢失"）。

    评审 T56：迁移 024 的 `orphaned_at` 是"孤儿事实何时失效"的标记（线上已有 34 条人工标过），
    不排除的话每次全量都把它们计入"真正丢失"，新产生的真丢失被噪声淹没、JSON 字段失去告警意义。
    缺列（旧库未迁移）时退化为旧口径。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(label_facts)").fetchall()}
    sql = ("SELECT COUNT(*) FROM label_facts WHERE q_norm_hash NOT IN "
           "(SELECT q_norm_hash FROM questions)")
    if "orphaned_at" in cols:
        sql += " AND (orphaned_at IS NULL OR orphaned_at='')"
    return conn.execute(sql).fetchone()[0]


def _run(args, wanted: set[str] | None = None) -> int:
    doc_list_report = {
        "doc_list_no_match": False,
        "doc_list_missing_hashes": [],
        "doc_list_gate_skipped": [],
        "skipped_doc_list_missing": 0,
    }
    doc_list_rc = 0
    if getattr(args, "doc_list", None):
        if wanted is None:
            wanted = _read_doc_list(args.doc_list)
        if not wanted:
            return _empty_doc_list_result(args)
    read_only = bool(args.dry_run or args.plan or args.stats)
    # 评审 T57：`--db` 写错时 create=True 会 mkdir + 跑全部迁移建出空库，随后把整批题写进去并
    # 退出 0。**写模式**下库必须已存在（由 intake 建），不存在就快速失败；只读模式保持原行为
    # （FileNotFoundError，既有 test_stats_does_not_create_missing_db 钉住）。已存在时仍走
    # create=True 以便跑迁移。
    if not read_only and not Path(args.db).exists():
        print(json.dumps({"verdict": "ABORT", "why": f"数据库不存在：{args.db}",
                          "note": "extract 不建空库；先用 kb intake 建库，或检查 --db 路径"},
                         ensure_ascii=False, indent=1), file=sys.stderr)
        return 2
    conn = db.connect(args.db, create=not read_only, readonly=read_only)
    if args.stats:
        n = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
        out = {"questions": n,
               "by_doc": conn.execute("SELECT COUNT(DISTINCT doc_hash) FROM questions").fetchone()[0],
               "qtype": dict(conn.execute("SELECT qtype, COUNT(*) FROM questions GROUP BY 1 ORDER BY 2 DESC").fetchall()),
               "conf": dict(conn.execute("SELECT conf, COUNT(*) FROM questions GROUP BY 1 ORDER BY 2 DESC").fetchall()),
               "freq_top10": [dict(r) for r in conn.execute(
                   "SELECT sample_q, n_distinct_docs, n_distinct_collections FROM question_freq "
                   "ORDER BY n_distinct_collections DESC LIMIT 10").fetchall()]}
        print(json.dumps(out, ensure_ascii=False, indent=1))
        conn.close()
        return 0

    pool, mapping = doc_pool(conn)
    pool_all = pool
    gate_statuses = _gate_statuses(conn)
    pool, gate_skipped = _filter_by_gate(pool, gate_statuses, args.require_gate)
    if getattr(args, "doc_list", None):
        pool_hashes = {h for h, _p in pool_all}
        eligible_hashes = {h for h, _p in pool}
        missing_hashes = sorted(wanted - pool_hashes)
        src, latest, _hashes = gate_statuses
        gate_skipped_docs = [
            {"doc_hash": h, "gate": src.get(h) or latest.get(h) or "ungated"}
            for h in sorted((wanted & pool_hashes) - eligible_hashes)
        ]
        pool = [x for x in pool if x[0] in wanted]
        doc_list_report.update({
            "doc_list_no_match": not pool,
            "doc_list_missing_hashes": missing_hashes,
            "doc_list_gate_skipped": gate_skipped_docs,
            "skipped_doc_list_missing": len(missing_hashes) + len(gate_skipped_docs),
        })
        doc_list_rc = 2 if not wanted else (1 if not pool else 0)
    # 只读计划展示补答溯源风险面；实际重抽按 hash 继承，不再整篇跳过。
    provenance_docs = _docs_with_answer_provenance(conn, [h for h, _p in pool])
    report_path = (None if (args.plan or args.dry_run or doc_list_rc)
                   else write_identity_report(mapping))
    if args.plan:
        print(json.dumps({
            "pool_docs": len(pool_all),
            "pool_after_gate": len(pool),
            "skipped_gate": gate_skipped,
            **doc_list_report,
            "answer_provenance_docs": len(provenance_docs),
            "md_mapped_sources": len(mapping.by_doc),
            "source_only": len(pool_all) - len(mapping.by_doc) - len(mapping.orphans),
            "orphan_md": len(mapping.orphans),
            "mapping": {k: v for k, v in mapping.report.items()
                        if k not in ("mapping", "conflicts", "duplicates", "orphans_list")},
            "report": None,
        }, ensure_ascii=False, indent=1))
        conn.close()
        return doc_list_rc

    # 产物台账先落"映射事实"（extracted_at 留空），增量判据才有输入
    if not args.dry_run and not doc_list_rc:
        products.sync_mapping(conn, mapping)
        conn.commit()
    pool_total = len(pool)
    if args.incremental:
        pool = [x for x in pool if products.needs_work(conn, x[0], x[1])]
    skipped_unchanged = pool_total - len(pool)
    if args.limit:
        pool = pool[:args.limit]
    started = time.perf_counter()
    if not args.dry_run and pool:
        mark_status(conn, [h for h, _p in pool], status.PROCESSING)
        conn.commit()
    n_docs = n_q = n_empty = n_err = n_reattached = n_answer_lost = 0
    n_state_loss_blocked = 0
    n_recomputable_state_reset = 0
    state_losses: list[dict] = []
    state_resets: list[dict] = []
    n_empty_preserved = 0
    qlist_hits: list[dict] = []
    qlist_new_hits: list[dict] = []
    qtype: dict[str, int] = {}
    conf: dict[str, int] = {}
    audit_totals = _new_stats()
    for i, (doc_hash, p) in enumerate(pool):
        try:
            audit = extract_doc_audit(doc_hash, p)
        except Exception as ex:  # noqa: BLE001
            n_err += 1
            # 失败留 processing：状态本身就是"下次从这续跑"的标记
            print(f"[warn] {p.name}: {type(ex).__name__}: {ex}", file=sys.stderr)
            continue
        rows, read_state = audit["rows"], audit["status"]
        if read_state == "read_error":
            n_err += 1
            print(f"[warn] {p.name}: 读取/解析失败，保留原记录", file=sys.stderr)
            continue
        for k in audit_totals:
            audit_totals[k] += audit[k]
        n_docs += 1
        if not rows:
            n_empty += 1
        n_q += len(rows)
        qlist_hit = {"doc_hash": doc_hash, "file": p.name, "questions": len(rows)}
        if audit.get("qlist_mode"):
            qlist_hits.append(qlist_hit)
        for r in rows:
            qtype[r["qtype"]] = qtype.get(r["qtype"], 0) + 1
            conf[r["conf"]] = conf.get(r["conf"], 0) + 1
        if not args.dry_run:
            old_n = conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?",
                                 (doc_hash,)).fetchone()[0]
            if not rows and old_n and not args.allow_empty_overwrite:
                n_empty_preserved += 1
                print(f"[warn] {p.name}: 本次 0 题但已有 {old_n} 条旧题，保留旧题不删除"
                      f"（确认清空请加 --allow-empty-overwrite；该文档若有补答溯源/治理字段，"
                      f"还需 --allow-state-loss）", file=sys.stderr)
                continue
            loss_report: dict = {}
            conn.execute("SAVEPOINT extract_one")
            try:
                n_reattached += store(
                    conn, doc_hash, rows,
                    # 2026-12-10 评审 C2：0 题覆盖只放行"删题行"；治理数据（补答溯源、
                    # 治理字段、最后一份 label_facts）必须显式 --allow-state-loss 才放行。
                    # 旧实现把 --allow-empty-overwrite 隐式当成状态损失授权。
                    # T43：--snapshot-state 是第三条路——先落快照再替换，事后可重挂。
                    allow_state_loss=args.allow_state_loss,
                    snapshot_state=getattr(args, "snapshot_state", False),
                    loss_report=loss_report)
                n_answer_lost += loss_report.get("provenance_count", 0)
                md_rel, md_hash, text_source = _product_loc(conn, doc_hash, mapping)
                products.upsert(conn, doc_hash, md_rel=md_rel, md_hash=md_hash,
                                text_source=text_source, input_path=p, questions_n=len(rows),
                                extracted_at=datetime.now().strftime(NOW_FMT))
                mark_status(conn, [doc_hash], status.PROCESSED)
                if audit.get("qlist_mode"):
                    # 题单门控命中留痕：document_events 首次记录 → 新命中，需人工核对前 N 篇。
                    is_new = not events.has(conn, doc_hash, events.KIND_QLIST_GATE)
                    events.append(conn, doc_hash, events.KIND_QLIST_GATE, {"questions": len(rows)})
                    if is_new:
                        qlist_new_hits.append(qlist_hit)
            except StateLossError as ex:
                conn.execute("ROLLBACK TO extract_one")
                conn.execute("RELEASE extract_one")
                n_err += 1
                n_state_loss_blocked += 1
                state_losses.append(ex.details)
                print(f"[warn] {p.name}: {ex}", file=sys.stderr)
                continue
            except Exception as ex:  # noqa: BLE001
                conn.execute("ROLLBACK TO extract_one")
                conn.execute("RELEASE extract_one")
                n_err += 1
                print(f"[warn] {p.name}: 落库失败 {type(ex).__name__}: {ex}", file=sys.stderr)
                continue
            else:
                conn.execute("RELEASE extract_one")
                reset_count = loss_report.get("recomputable_state_count", 0)
                if reset_count:
                    n_recomputable_state_reset += reset_count
                    state_resets.append({
                        "doc_hash": doc_hash, "count": reset_count,
                        "qids": loss_report["recomputable_state_qids"],
                        "fields": loss_report["recomputable_state_fields"]})
            if (i + 1) % 50 == 0:            # 增量/长批次的分块提交（崩溃只回退当前块）
                conn.commit()
        if (i + 1) % 200 == 0:
            print(f"[prog] {i + 1}/{len(pool)} docs, {n_q} questions", file=sys.stderr)
    close_word()        # Word COM 只在抽取阶段用；批次结束立刻释放，不带着宿主进程进落库/统计
    if not args.dry_run:
        # 全量才清孤儿；--limit/大量报错时禁用清理，避免把未处理部分误判为孤儿
        purge_skipped = None
        if args.incremental:
            purge_skipped = "incremental"
        elif getattr(args, "doc_list", None):
            purge_skipped = "doc-list"
        elif args.limit:
            purge_skipped = "limit"
        elif n_err > max(1, int(len(pool_all) * 0.05)):
            purge_skipped = "errors"
        n_purged = 0
        if not purge_skipped:
            try:
                purge_report = {}
                n_purged = purge_orphans(conn, {k for k, _ in pool_all},
                                         allow_state_loss=args.allow_state_loss,
                                         snapshot_state=getattr(args, "snapshot_state", False),
                                         loss_report=purge_report)
                n_recomputable_state_reset += purge_report.get("recomputable_state_count", 0)
                state_resets.extend(purge_report.get("recomputable_state_docs", []))
            except StateLossError as ex:
                n_err += 1
                n_state_loss_blocked += 1
                state_losses.append(ex.details)
                purge_skipped = "state-loss"
                print(f"[warn] 孤儿清理已拒绝：{ex}", file=sys.stderr)
        # 评审 T56：迁移 024 的 orphaned_at 是"孤儿事实何时失效"的标记（线上已有 34 条），
        # 不排除的话每次全量都把它们计入"重切后真正丢失"，新产生的真丢失被噪声淹没。
        n_lost = _count_lost_label_facts(conn)
        if n_lost:
            print(f"[warn] label_facts 有 {n_lost} 条打标已无对应题（重切后真正丢失），"
                  f"详见 docs/项目审核报告/修复方案-2026-11-19.md F1", file=sys.stderr)
        conn.commit()
    else:
        purge_skipped, n_lost = None, 0
    elapsed = time.perf_counter() - started
    for hit in qlist_new_hits[:QLIST_REVIEW_N]:
        print(f"[review] 新命中题单门控：{hit['file']}（{hit['doc_hash']}，{hit['questions']} 题）"
              f"——需人工核对切题结果后再 refresh", file=sys.stderr)
    if len(qlist_new_hits) > QLIST_REVIEW_N:
        print(f"[review] 另有 {len(qlist_new_hits) - QLIST_REVIEW_N} 篇新命中题单门控未逐条列出，"
              f"详见输出 qlist_gate.review_sample 之外的 new_hits", file=sys.stderr)
    print(json.dumps({
        "docs": n_docs, "questions": n_q, "empty_docs": n_empty,
        "empty_preserved": n_empty_preserved, "errors": n_err,
        "incremental": args.incremental, "skipped_unchanged": skipped_unchanged,
        "skipped_gate": gate_skipped,
        **doc_list_report,
        "answer_provenance_skipped": 0,
        "answer_provenance_lost": n_answer_lost if not args.dry_run else 0,
        "state_loss_blocked": n_state_loss_blocked,
        "state_loss": state_losses,
        "recomputable_state_reset": n_recomputable_state_reset if not args.dry_run else 0,
        "recomputable_state_resets": state_resets if not args.dry_run else [],
        "purged_orphan_docs": n_purged if not args.dry_run else 0,
        "purge_skipped": purge_skipped,
        "label_reattached": n_reattached if not args.dry_run else 0,
        "label_facts_lost": n_lost,
        "dry_run": args.dry_run, "elapsed_sec": round(elapsed, 1),
        "backup": getattr(args, "backup_path", None),
        "identity": {"md_mapped_sources": len(mapping.by_doc),
                     "orphan_md": len(mapping.orphans),
                     "ambiguous": mapping.report.get("ambiguous", 0),
                     "multi_md_docs": mapping.report.get("docs_multi_md", 0),
                     "report": str(report_path)},
        "products": products.summary(conn) if not args.dry_run else {},
        "qtype": qtype, "conf": conf,
        # 静默丢弃/截断留痕：只报计数不报明细，避免大库把 JSON 撑爆
        "dropped_short_norm": audit_totals["dropped_short_norm"],
        "dropped_dup_qkey": audit_totals["dropped_dup_qkey"],
        "truncated_q": audit_totals["truncated_q"],
        "truncated_a": audit_totals["truncated_a"],
        "qlist_gate": {
            "hits": len(qlist_hits),
            "new_hits": len(qlist_new_hits),
            "review_required_n": min(len(qlist_new_hits), QLIST_REVIEW_N),
            "review_sample": qlist_new_hits[:QLIST_REVIEW_N],
            "hit_docs": qlist_hits,
        },
    }, ensure_ascii=False, indent=1))
    conn.close()
    # 有抽取/落库失败必须让自动化看到非零：仅靠 processing 状态无法区分“全成功/部分成功”。
    if n_err:
        return 1
    return doc_list_rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="P1-1：题块落 questions 表")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stats", action="store_true", help="只看 questions 表分布")
    ap.add_argument("--plan", action="store_true",
                    help="只看身份映射与题池规模（不读正文、不写库）")
    ap.add_argument("--incremental", action="store_true",
                    help="只处理新增/变更文档（按 document_products 的 size/mtime 判定）")
    ap.add_argument("--require-gate", action="store_true",
                    help="T30：无 gate 结论的文档也跳过（默认只跳过已知 review/fail）")
    ap.add_argument("--allow-empty-overwrite", action="store_true",
                    help="允许 0 题结果覆盖已有旧题（默认保留旧题并告警）；"
                         "只放行删题行，无法对齐的补答溯源/治理字段/标签事实仍需 --allow-state-loss")
    ap.add_argument("--no-backup", action="store_true",
                    help="跳过写前热备份（默认每次写库前 backup_db 一次；仅在磁盘紧张或"
                         "已自行备份时使用）")
    ap.add_argument("--doc-list",
                    help="只处理清单里的 doc_hash（每行一个，# 开头为注释）；"
                         "用于定向补切，自动跳过孤儿清理与全量统计口径")
    ap.add_argument("--allow-state-loss", "--allow-answer-loss", dest="allow_state_loss",
                    action="store_true",
                    help="显式允许丢弃无法按 q_norm_hash 对齐的补答溯源、治理字段或最后一份标签事实")
    ap.add_argument("--snapshot-state", dest="snapshot_state", action="store_true",
                    help="T43：替换前把对不齐的治理字段落进 governed_snapshots，替换后可用 "
                         "`remap_state --reattach --apply` 挂回（不丢数据，但不在本题行上）")
    args = ap.parse_args(argv)
    if args.limit < 0:
        # Python 切片允许负数：--limit -1 会处理"除最后 1 件之外的整个池"（ISSUE-07）
        ap.error("--limit 必须大于等于 0（0 表示不限制）")
    wanted = _read_doc_list(args.doc_list) if args.doc_list else None
    if wanted is not None and not wanted:
        return _empty_doc_list_result(args)
    if args.dry_run or args.plan or args.stats:      # 只读，不进写锁
        return _run(args, wanted)
    db_path = Path(args.db)
    try:
        with wlock.write_lock("kb", tool="extract", build_dir=db_path.parent, target=db_path):
            if not args.no_backup and db_path.exists():
                # 2026-12-10 评审 C1：store() 先 DELETE questions 再重写，且每 50 篇提交一次；
                # 中断（Ctrl-C/断电/OOM/被 kill）会留下"一半新题一半旧题"的混合库。
                # 其余写库工具（clean_qtext/qsalvage/migrate_norm/retire/purge/intake/
                # batch_label）写前都调 backup_db，只有 extract 没有——这里补齐。
                args.backup_path = str(db.backup_db(db_path))
            return _run(args, wanted)
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex),
                          "note": "另有工具在写 kb.sqlite；extract 不与之并行，稍后重试"},
                         ensure_ascii=False, indent=1))
        return 2


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
