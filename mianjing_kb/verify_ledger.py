# -*- coding: utf-8 -*-
"""verify_ledger：G1-G8 核账门禁（docs/15 §2 方案，2026-11-17 审核后落地）。

与 docs/15 原方案的两处实现偏差（docs/17 §5 有记录）：
  1. 输出为 build/verify_report.json + verify_report.md——gate_report.json 已由
     gate.py --audit 占用（文本质量维度，dispatch/ocr_merge 消费），核账门禁用独立产物；
  2. 「影子库 + 原子切换」属 refresh.py（K1 编排）职责，本脚本只做校验与清单产出。

门禁七道（每道对应一次真实事故，判定规则见 docs/15 §2 表格）：
  G1 源-库全覆盖（硬）：status='classified' 每篇须「doc_contents 有行 且 有题」，
     否则须在 meta/skip_log.json 登记明确原因
     （no_text_layer / garbled / converted_only / duplicate_of / no_question）
  G2 转换链闭环（硬）：磁盘 md 未进 doc_contents → FAIL；ocr_text 有全文却无 md → FAIL；
     doc_contents 有行却 0 题且未标 no_question → FAIL
  G3 主题唯一口径（硬）：检索库 questions.topic 空串/'未分类' 计数须为 0；两种表示混用即口径问题
  G4 索引一致性（硬）：vec_questions 与 questions 行数相等且 qid(rowid) 集合相等；
     questions_fts 同数。vec 表未建 → WARN（向量层是可选层，embed_questions 未跑）
  G5 台账-磁盘一致（硬）：classified → src_path 在盘；superseded → 在 99 区或已删且留痕
     （note / build/retire_log.csv）；99 区每件都能在台账找到
  G6 打标质量（软→硬）：labels_staging 未建（线上打标未启用），报 SKIP
  G8 单身份（硬）：有源回链的 md 产物不得再有 `md-mirror:` 身份的题行（P0-1 双份检测）
  G7 文档一致性（软，--docs）：README 声称的测试数 vs pytest --collect-only 实际；
     「尚未实现」清单不得列 mianjing_kb/ 已存在的脚本；docs 编号范围 vs docs/ 实际

输出（build/）：
  verify_report.json / verify_report.md   任一硬门禁 FAIL 即非 0 退出
  backfill_plan.csv                        G1/G2 FAIL 项即补录清单（门禁即清单）

用法：
    python -m mianjing_kb.verify_ledger            # G1-G5 + G6/G6b + G8 + G10（刷新后必跑）
    python -m mianjing_kb.verify_ledger --docs     # 加 G7（pre-commit / 文档变更后）
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.kb import atomic, config, events, hashing, labelspec, status  # noqa: E402
from mianjing_kb.kb.db import ANSWER_BLANK_SQL  # noqa: E402
from mianjing_kb.kb.vocab import topic_vocab  # noqa: E402

NOW_FMT = "%Y-%m-%dT%H:%M:%S"
SKIP_REASONS = ("no_text_layer", "garbled", "converted_only", "duplicate_of",
                "no_question", "chunker_no_split", "no_md_artifact")
# G6 的 OK 判定直接决定 merge 能否继续，等级必须是硬（"软→硬"字符串永远不会进 hard_fail）
LEVEL_HARD = "硬"
LEVEL_SOFT = "软"
# 强制门禁：与 refresh.REQUIRED_GATES 同源（tests/test_verify_ledger.py 断言两者一致）。
# 只有这 8 道的 FAIL/SKIP 决定 verdict 与退出码；G6/G6b 是硬门但不拦切换（docs/32 §2），
# staging 空 → SKIP 是文档化的正常态，不能因此把 verdict 打成 FAIL。
ENFORCED_GATES = ("G1", "G2", "G3", "G4", "G5", "G8", "G9", "G10")
BLOCKING_STATES = ("FAIL", "SKIP")


def blocking_gates(gates: list[dict]) -> list[dict]:
    """决定 verdict/退出码的门禁：强制硬门的 FAIL **与 SKIP**。

    SKIP = 关卡根本没跑成（检索库未建、题池为空……），按失败处理——与
    refresh.check_gates 同口径（"SKIP 说明关卡根本没跑，按失败处理，不能当成通过"）。
    旧实现只统计 FAIL，会把"没跑成的门"写成 verdict=PASS（2026-12-10 评审 S2）。
    """
    return [g for g in gates
            if g["id"] in ENFORCED_GATES
            and g.get("level") == LEVEL_HARD
            and g.get("state") in BLOCKING_STATES]


def norm_stem(stem: str) -> str:
    """stem 归一：去首尾空白 + 小写——台账文件名可能带尾随空格（如「面向字节_Java集合 .pdf」），
    md 落盘侧 safe_name 已 strip；大小写差异（Redis/redis）同样存在。"""
    return stem.strip().lower()


def base_stem(stem: str) -> str:
    """剥 `<stem>_<hash8>`（reconvert 单下划线）/ `<stem>__<hash8>`（backfill 双下划线）
    同名冲突后缀。双下划线必须先判且判两位，否则剥成 `stem_` 留尾（2026-11-17 审核修复，
    同 build_db._base_stem）。"""
    if len(stem) > 10 and stem[-10] == "_" and stem[-9] == "_" and \
            all(c in "0123456789abcdef" for c in stem[-8:]):
        return stem[:-10]
    if len(stem) > 9 and stem[-9] == "_" and \
            all(c in "0123456789abcdef" for c in stem[-8:]):
        return stem[:-9]
    return stem


def mirror_hash_of(md_rel: str) -> str:
    """md 镜像行的 doc_hash 口径：sha256("md-mirror:"+rel)[:16]（extract/build_db 同款）。"""
    return hashlib.sha256(("md-mirror:" + md_rel).encode("utf-8")).hexdigest()[:16]


def load_skip_entries() -> dict[str, dict]:
    """原始 skip 条目（含 note/target），供 duplicate_of 目标回查。"""
    f = config.META_DIR / "skip_log.json"
    if not f.exists():
        return {}
    data = json.loads(f.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for x in data.get("items", []):
        rel = x["rel"].replace("\\", "/")
        item = dict(x)
        item["rel"] = rel
        item["reason"] = (x.get("reason") or "").strip()
        reason = item["reason"]
        if reason == "duplicate_of" and not (x.get("target") or x.get("note")):
            item["reason"] = "duplicate_of:no_target"
        out[rel] = item
    return out


def load_skip_log() -> dict[str, str]:
    """meta/skip_log.json → {rel: reason}。rel 可填源相对路径或 md 相对路径（均 posix）。

    原因必须是 SKIP_REASONS 之一；`duplicate_of` 还必须带目标（note/target），否则记成
    `duplicate_of:no_target`，由 G1/G2 当无效豁免报 FAIL——空串/拼错原因不再静默放行。
    """
    return {rel: x["reason"] for rel, x in load_skip_entries().items()}


def skip_reason_ok(reason: str | None, allowed: tuple[str, ...] = SKIP_REASONS) -> bool:
    return bool(reason) and reason in allowed


def _gate(gid: str, name: str, level: str, state: str, fails: list, detail: dict, sql: str) -> dict:
    """门禁结论必须带 SQL 与口径（docs/15 §2.1-5）。"""
    return {"id": gid, "name": name, "level": level, "state": state,
            "fails": fails, "detail": detail, "sql": sql}


def _rel_to_md_map() -> dict[str, str]:
    """源 rel → md_rel 精确映射（backfill log ok 行 + gate_report 落盘行）。

    G1 原只用 stem 首中链接，同 stem 多源（华为校招面经.pdf 在多目录）会链错源
    → mirror hash 判错 → 误报 FAIL（2026-11-17 chunker 增强复核时抓到 28 件）。
    """
    build = Path(config.BUILD_DIR)
    m: dict[str, str] = {}
    log_p = build / "backfill_convert_log.json"
    if log_p.exists():
        for l in json.loads(log_p.read_text(encoding="utf-8")):
            if l.get("ok") and l.get("md"):
                m[l["rel"].replace("\\", "/")] = l["md"].replace("\\", "/")
    gate_p = build / "gate_report.json"
    if gate_p.exists():
        for r in json.loads(gate_p.read_text(encoding="utf-8")).get("rows", []):
            md = r.get("md")
            if not md:
                continue
            try:
                md_rel = Path(md).relative_to(config.QUESTION_MD_DIR).as_posix()
            except ValueError:
                continue
            m[r["rel"].replace("\\", "/")] = md_rel
    return m


# ---------------- G1 源-库全覆盖 ----------------
def g1_coverage(kb_conn, out_conn, skip: dict[str, str],
                skip_entries: dict[str, dict] | None = None) -> dict:
    """内容池每篇（classified/processing/processed）：doc_contents 有行 且 有题；否则须在 skip_log 登记原因。

    md 镜像关联口径：源 file_name stem 剥 hash 后缀 ↔ doc_contents.md_rel stem 剥后缀
    （build_db 的 by_stem 同款；同名多源取首个是已知局限，报告 detail 注明）。
    """
    pool_sql = f"status IN {status.sql_in(status.INGESTED)}"
    sql = (f"SELECT doc_hash,file_name,dir_path,src_path FROM source_documents WHERE {pool_sql}; "
           "-- 有题判定: questions.doc_hash ∈ {源doc_hash} ∪ {md镜像mirror_hash}")
    rows = kb_conn.execute(
        "SELECT doc_hash, file_name, dir_path, src_path, category, ext "
        f"FROM source_documents WHERE {pool_sql}").fetchall()
    dc_doc = {r[0] for r in out_conn.execute(
        "SELECT DISTINCT doc_hash FROM doc_contents WHERE doc_hash IS NOT NULL")}
    q_docs = {r[0] for r in out_conn.execute("SELECT DISTINCT doc_hash FROM questions")}
    md_rels_by_stem: dict[str, list[str]] = {}
    for (rel,) in out_conn.execute("SELECT DISTINCT md_rel FROM doc_contents"):
        # base_stem 剥 __hash8/_hash8 后缀 + norm_stem 归一空白/大小写，缺一不可
        md_rels_by_stem.setdefault(norm_stem(base_stem(Path(rel).stem)), []).append(rel)
    db_mds = {x.replace("\\", "/") for rels in md_rels_by_stem.values() for x in rels}
    known_rels = {x.replace("\\", "/") for x in db_mds}
    for r in rows:
        rel = f"{r['dir_path']}/{r['file_name']}" if r["dir_path"] else r["file_name"]
        known_rels.add(rel.replace("\\", "/"))

    fails, n_skip = [], 0
    exact_map = _rel_to_md_map()
    n_exact = 0
    # 2026-12-10 评审 S4（按推荐：先只读评估，不动判据）：统计"同名多源 + 靠同名族兜底
    # 才算有 doc_contents"的文档。生产上先看这个计数，再决定要不要把 G1 改成纯按身份校验。
    stem_sources: dict[str, list[str]] = {}
    for r in rows:
        stem_sources.setdefault(
            norm_stem(base_stem(Path(r["file_name"]).stem)), []).append(r["doc_hash"])
    n_stem_fallback = n_borrowed_doc = n_borrowed_pass = 0
    borrowed_samples: list[dict] = []
    for r in rows:
        rel = f"{r['dir_path']}/{r['file_name']}" if r["dir_path"] else r["file_name"]
        stem = norm_stem(base_stem(Path(r["file_name"]).stem))
        # 优先用转换日志/门禁报告里的精确源→md 映射；找不到才退回同名族。
        # 同名多源时族匹配会把"另一份源转出的 md"算成本源已覆盖（review HIGH）。
        exact = exact_map.get(rel.replace("\\", "/"))
        if exact:
            # 映射给的是"未加 __hash8"的 md 名，build_db 落盘会加后缀；按目录 + base_stem
            # 精确收敛到实际 md_rel，找不到就判未覆盖，不再退回同名族掩盖。
            mdp = Path(exact)
            exact_mds = [
                m for m in db_mds
                if Path(m).parent.as_posix() == mdp.parent.as_posix()
                and norm_stem(base_stem(Path(m).stem)) == norm_stem(base_stem(mdp.stem))
            ]
            md_rels = exact_mds
            n_exact += 1
        else:
            md_rels = md_rels_by_stem.get(stem, [])
        mirrors = [mirror_hash_of(x) for x in md_rels]
        has_doc = (r["doc_hash"] in dc_doc) or bool(md_rels)
        has_q = (r["doc_hash"] in q_docs) or any(m in q_docs for m in mirrors)
        if not exact:
            n_stem_fallback += 1
            shared = len(stem_sources.get(stem, [])) > 1
            if shared and has_doc and r["doc_hash"] not in dc_doc:
                # 自身没有 doc_contents 行，靠同名族的 md 算"已覆盖"——同名多源时可能张冠李戴
                n_borrowed_doc += 1
                if has_q:
                    n_borrowed_pass += 1
                if len(borrowed_samples) < 10:
                    borrowed_samples.append({
                        "rel": rel, "doc_hash": r["doc_hash"], "stem": stem,
                        "shared_sources": len(stem_sources.get(stem, [])),
                        "has_questions": "Y" if has_q else "N"})
        if has_doc and has_q:
            continue
        if rel in skip:
            why = skip[rel]
            if skip_reason_ok(why):
                if why == "duplicate_of":
                    item = (skip_entries or {}).get(rel.replace("\\", "/"), {})
                    target = (item.get("target") or item.get("note") or "").strip()
                    if target.startswith("duplicate_of:"):
                        target = target.split(":", 1)[1].strip()
                    target = target.replace("\\", "/")
                    bad_target = None
                    if not target or target not in known_rels:
                        bad_target = "duplicate_of 目标必须能在台账/md 中找到"
                    elif target == rel.replace("\\", "/"):
                        # 候选 #59：自指豁免——自己不能证明自己是重复件
                        bad_target = "duplicate_of 目标不能是自身"
                    else:
                        # 候选 #59：循环豁免——A→B→A 互相担保等于没有覆盖证据。
                        # 沿 duplicate_of 链追到非 duplicate_of 的登记或已覆盖文档为止。
                        chain = {rel.replace("\\", "/")}
                        cur = target
                        while True:
                            if cur in chain:
                                bad_target = "duplicate_of 目标形成循环引用"
                                break
                            chain.add(cur)
                            nxt = (skip_entries or {}).get(cur)
                            if not nxt or nxt.get("reason") != "duplicate_of":
                                break       # 链尾不是 duplicate_of 豁免：目标本身须有覆盖
                            t2 = (nxt.get("target") or nxt.get("note") or "").strip()
                            if t2.startswith("duplicate_of:"):
                                t2 = t2.split(":", 1)[1].strip()
                            t2 = t2.replace("\\", "/")
                            if not t2 or t2 not in known_rels:
                                bad_target = "duplicate_of 链上的目标必须能在台账/md 中找到"
                                break
                            cur = t2
                    if bad_target:
                        fails.append({"rel": rel, "file_name": r["file_name"], "ext": r["ext"],
                                      "category": r["category"], "skip_reason": why,
                                      "target": target, "suggest": bad_target})
                        continue
                n_skip += 1
                continue
            fails.append({"rel": rel, "file_name": r["file_name"], "ext": r["ext"],
                          "category": r["category"], "skip_reason": why,
                          "suggest": "skip_log 原因非法：改成 SKIP_REASONS 之一"})
            continue
        fails.append({"rel": rel, "file_name": r["file_name"], "ext": r["ext"],
                      "category": r["category"],
                      "has_doc_contents": "Y" if has_doc else "N",
                      "has_questions": "Y" if has_q else "N",
                      "suggest": "backfill_convert --convert" if not has_doc else "extract 重跑"})
    state = "PASS" if not fails else "FAIL"
    # ---- 三库对账（P1-5，2026-12-15）----
    # 台账（source_documents）/ 工作库（kb.sqlite questions）/ 检索库（面经库.db questions）
    # 三个数口径不同，长期只能"各说各话"。这里把三个数与差额来源一起打出来：
    # 差额 = 源文档状态不在 INGESTED 的题（build_db 的入池条件），不是丢数据。
    n_ledger_docs = len(rows)

    def _count(conn, sql: str) -> int | None:
        """测试小库/旧库可能缺表，缺表时返回 None 而不是让 G1 崩掉。"""
        try:
            return conn.execute(sql).fetchone()[0]
        except Exception:  # noqa: BLE001 —— 缺表/缺列只影响对账信息，不影响 G1 判定
            return None

    n_ledger_q = _count(kb_conn, "SELECT COUNT(*) FROM questions")
    n_out_q = _count(out_conn, "SELECT COUNT(*) FROM questions")
    n_out_docs = _count(out_conn, "SELECT COUNT(*) FROM documents")
    # `_count` 缺表时返回 None；差额必须跟着变成 None，不能拿 None 去相减
    # （2026-12-15 复核：`n_ledger_q - n_out_q` 在缺 questions 表的工作库上直接 TypeError，
    #  "缺表不崩 G1"的守卫等于没生效）。
    delta_q = (n_ledger_q - n_out_q
               if n_ledger_q is not None and n_out_q is not None else None)
    try:
        q_by_status = {(r[0] or "(无源文档)"): r[1] for r in kb_conn.execute(
            "SELECT sd.status, COUNT(*) FROM questions q "
            "LEFT JOIN source_documents sd ON sd.doc_hash=q.doc_hash GROUP BY sd.status")}
    except Exception:  # noqa: BLE001
        q_by_status = {}
    n_q_ingested = sum(v for k, v in q_by_status.items() if k in status.INGESTED)
    return _gate("G1", "源-库全覆盖", "硬", state, fails,
                 {"classified": n_ledger_docs, "skipped_by_log": n_skip,
                  "exact_rel_mapped": n_exact,
                  "stem_fallback_docs": n_stem_fallback,
                  "stem_borrowed_doc": n_borrowed_doc,
                  "stem_borrowed_pass": n_borrowed_pass,
                  "stem_borrowed_samples": borrowed_samples,
                  "three_db_reconcile": {
                      "ledger_pool_docs": n_ledger_docs,
                      "ledger_questions": n_ledger_q,
                      "retrieval_questions": n_out_q,
                      "retrieval_documents": n_out_docs,
                      "ledger_questions_by_source_status": q_by_status,
                      "ledger_questions_ingested": n_q_ingested,
                      "delta_questions": delta_q,
                      "note": "检索库题数 = 工作库题数 −（源文档状态非 ingested 的题）"
                              "−（无源文档的孤儿题中，doc_hash 不在 build_db 合格镜像集里的部分）；"
                              "差额是入池口径，不是丢数据。三个数口径不同，不可直接相减比较。"},
                  "note": "优先精确源→md 映射（backfill/gate_report），找不到才按同名族判定；"
                          "stem_borrowed_* 是同名多源下靠同名族才算已覆盖的文档数——"
                          "先在生产上只读复核这个计数，再决定是否把 G1 改成纯按身份校验"
                          "（docs/64 S4）"}, sql)


# ---------------- G2 转换链闭环 ----------------
def g2_chain(out_conn, md_root: Path, ocr_root: Path, skip: dict[str, str]) -> dict:
    """三段链：md→doc_contents、ocr_text→md、doc_contents→questions。"""
    sql = ("磁盘 rglob('*.md') vs doc_contents.md_rel; "
           "build/ocr_text/<rel>.txt vs md stem; "
           "doc_contents(doc_hash,mirror_hash) vs questions.doc_hash 计数")
    fails = []
    # ① 磁盘 md 未进 doc_contents
    disk_mds = {p.relative_to(md_root).as_posix() for p in md_root.rglob("*.md")} \
        if md_root.exists() else set()
    db_mds = {r[0] for r in out_conn.execute("SELECT DISTINCT md_rel FROM doc_contents")}
    for rel in sorted(disk_mds - db_mds):
        if skip_reason_ok(skip.get(rel)):
            continue
        fails.append({"rel": rel, "kind": "md_not_in_db", "suggest": "build_db 重建"})

    # ② ocr_text 有全文却无 md（350道 事故回归样本）
    if ocr_root.exists():
        md_stems = {norm_stem(base_stem(p.stem)) for p in md_root.rglob("*.md")} if md_root.exists() else set()
        for txt in sorted(ocr_root.rglob("*.txt")):
            src_rel = txt.relative_to(ocr_root).as_posix()
            if src_rel.endswith(".txt"):
                src_rel = src_rel[:-4]
            if norm_stem(base_stem(Path(src_rel).stem)) in md_stems:
                continue
            if skip_reason_ok(skip.get(src_rel)) or skip_reason_ok(skip.get(Path(src_rel).name)):
                continue
            fails.append({"rel": src_rel, "kind": "ocr_text_no_md",
                          "suggest": "backfill_convert --merge-ocr / ocr_merge"})

    # ③ doc_contents 有行却 0 题且未登记原因（no_question=真无题；chunker_no_split=讲解型 md
    #    切不出，chunker 增强前如实记账，docs/15「skip_log 是一等公民」）
    ok_skip = {"no_question", "chunker_no_split"}
    for md_rel, doc_hash, mirror in out_conn.execute(
            "SELECT md_rel, doc_hash, mirror_hash FROM doc_contents"):
        n = out_conn.execute(
            "SELECT COUNT(*) FROM questions WHERE doc_hash IN (?, ?)",
            (doc_hash, mirror)).fetchone()[0]
        if n == 0 and skip.get(md_rel) not in ok_skip:
            fails.append({"rel": md_rel, "kind": "md_zero_questions", "suggest": "extract 重跑"})
    state = "PASS" if not fails else "FAIL"
    return _gate("G2", "转换链闭环", "硬", state, fails,
                 {"disk_mds": len(disk_mds), "db_mds": len(db_mds)}, sql)


# ---------------- G3 主题唯一口径 ----------------
def g3_topic(out_conn) -> dict:
    """topic 空串/'未分类' 计数须为 0；两种表示混用即口径问题（K12 待统一）。"""
    sql = ("SELECT COUNT(*) FROM questions WHERE topic='' OR topic IS NULL; "
           "SELECT COUNT(*) FROM questions WHERE topic='未分类';")
    empty = out_conn.execute(
        "SELECT COUNT(*) FROM questions WHERE topic='' OR topic IS NULL").fetchone()[0]
    uncls = out_conn.execute(
        "SELECT COUNT(*) FROM questions WHERE topic='未分类'").fetchone()[0]
    fails = []
    if empty:
        fails.append({"kind": "topic_empty", "count": empty})
    if uncls:
        fails.append({"kind": "topic_unclassified", "count": uncls})
    if empty and uncls:
        fails.append({"kind": "mixed_representation", "note": "空串与'未分类'混用，先统一口径(K12)"})
    state = "PASS" if not fails else "FAIL"
    return _gate("G3", "主题唯一口径", "硬", state, fails,
                 {"empty": empty, "unclassified": uncls}, sql)


# ---------------- G4 索引一致性 ----------------
G4_FTS_PROBE_N = 256


def _fts_content_probe(out_conn, qids: list[int], sample_n: int = G4_FTS_PROBE_N) -> dict:
    """抽样核对 FTS 索引词项与 questions 现行正文一致（纯只读）。

    2026-12-23 复核补强：external content 下 MATCH 走索引、列值读 questions；若直接
    UPDATE questions.q_text/a_text 而未重建索引，docsize 行集仍相等，FTS5 的
    integrity-check 也只校验索引自身结构、不重算外部正文词项——搜索会静默继续用旧词项。
    按 qid 均匀抽样至多 `sample_n` 条，从当前 q_text（无词元时退 a_text）取一个 ≥3 字的
    词元，要求 `MATCH 该词元 AND rowid=qid` 能命中：命中说明该行现行正文确实在索引里。
    """
    n = len(qids)
    if n == 0:
        return {"checked": 0, "misses": []}
    qcols = {r[1] for r in out_conn.execute("PRAGMA table_info(questions)")}
    text_cols = [c for c in ("q_text", "a_text") if c in qcols]
    if not text_cols:
        return {"checked": 0, "misses": [], "skipped": "questions 无 q_text/a_text 列"}
    k = min(max(1, int(sample_n)), n)
    sample = list(qids) if k == n else [
        qids[i * (n - 1) // (k - 1)] for i in range(k)]
    misses: list[dict] = []
    checked = 0
    for qid in sample:
        row = out_conn.execute(
            f"SELECT {','.join(text_cols)} FROM questions WHERE qid=?", (qid,)).fetchone()
        if row is None:
            continue
        probe = ""
        for text in row:
            m = re.search(r"\w{3,}", text or "")
            if m:
                probe = m.group(0)[:8]
                break
        if not probe:
            continue
        checked += 1
        hit = out_conn.execute(
            "SELECT 1 FROM questions_fts WHERE questions_fts MATCH ? AND rowid=? LIMIT 1",
            ('"' + probe.replace('"', '""') + '"', qid)).fetchone()
        if not hit:
            misses.append({"qid": qid, "probe": probe})
    return {"checked": checked, "misses": misses}


def g4_index(out_conn) -> dict:
    """vec_questions / questions_fts 与 questions 行数与 qid 集合一致。

    T1 起 vec0 还须带 topic/qtype/difficulty/q_key 元数据，并与 questions 同行一致；
    旧表只有 embedding 时判 FAIL——带过滤的 KNN 会静默退化成后过滤。
    2026-12-23：FTS 行集查 `questions_fts_docsize`，并抽样做 MATCH+rowid 正文探针
    （见 `_fts_content_probe`）。
    """
    sql = ("SELECT COUNT(*) FROM questions; SELECT COUNT(*) FROM vec_questions; "
           "SELECT rowid FROM vec_questions; SELECT id FROM questions_fts_docsize; "
           "vec0 metadata: topic/qtype/difficulty 与 questions 逐行相等; "
           "FTS 内容抽样 256 条: 现行题干/答案词元 MATCH + rowid 命中")
    # 2026-12-23（性能评审 P2-1）：questions_fts 改 external content（content='questions'）后，
    # `SELECT rowid FROM questions_fts` 直接读 questions 表本身，行数/集合比对恒相等（空检查）。
    # 改为查 FTS5 的影子表 `questions_fts_docsize`（索引里真实存在的文档 id；普通 FTS 表也有此表）。
    n_q = out_conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    has_vec = out_conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='vec_questions'").fetchone()[0] > 0
    if not has_vec:
        return _gate("G4", "索引一致性", "硬", "WARN", [],
                     {"questions": n_q, "note": "vec_questions 未建（embed_questions.py 未跑），向量层可选"},
                     sql)
    try:
        n_vec = out_conn.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0]
        vec_ids = {r[0] for r in out_conn.execute("SELECT rowid FROM vec_questions")}
    except Exception as ex:  # noqa: BLE001 —— vec0 扩展未加载（sqlite_vec 不可用）时无法校验
        return _gate("G4", "索引一致性", "硬", "FAIL", [
            {"kind": "vec_unavailable", "error": f"{type(ex).__name__}: {ex}",
             "note": "vec_questions 存在但 sqlite_vec 扩展未加载：硬门禁不能降级 WARN 放行"}],
            {"questions": n_q, "note": "向量表存在但扩展不可用"}, sql)
    q_ids = {r[0] for r in out_conn.execute("SELECT qid FROM questions")}
    try:
        n_fts = out_conn.execute("SELECT COUNT(*) FROM questions_fts_docsize").fetchone()[0]
        fts_ids = {r[0] for r in out_conn.execute("SELECT id FROM questions_fts_docsize")}
    except Exception as ex:  # noqa: BLE001 —— FTS 表缺失/损坏时必须 FAIL，不能抛栈中断整轮门禁
        return _gate("G4", "索引一致性", "硬", "FAIL", [
            {"kind": "fts_unavailable", "error": f"{type(ex).__name__}: {ex}"}],
            {"questions": n_q, "vec": n_vec, "note": "questions_fts 缺失或 questions_fts_docsize 不可查询"},
            sql)
    fails = []
    if n_vec != n_q or vec_ids != q_ids:
        fails.append({"kind": "vec_mismatch", "questions": n_q, "vec": n_vec,
                      "qid_diff": len(q_ids ^ vec_ids)})
    # T1 元数据校验：列存在 + 逐行值一致（topic/qtype 必须非空；difficulty 允许 NULL）
    try:
        cols = {r[1] for r in out_conn.execute("PRAGMA table_info(vec_questions)")}
    except Exception:  # noqa: BLE001
        cols = set()
    need = {"topic", "qtype", "difficulty", "q_key"}
    if not need <= cols:
        fails.append({"kind": "vec_metadata_missing", "columns": sorted(cols),
                      "required": sorted(need),
                      "note": "旧 vec0 只有 embedding；必须 --reembed 重建"})
    else:
        meta_bad = out_conn.execute(
            "SELECT COUNT(*) FROM vec_questions v JOIN questions q ON q.qid=v.rowid "
            "WHERE COALESCE(v.topic,'') != COALESCE(q.topic,'') "
            "   OR COALESCE(v.qtype,'') != COALESCE(q.qtype,'') "
            "   OR COALESCE(v.q_key,'') != COALESCE(q.q_key,'') "
            "   OR COALESCE(CAST(v.difficulty AS TEXT),'') "
            "      != COALESCE(CAST(COALESCE(q.difficulty,-1) AS TEXT),'')").fetchone()[0]
        empty_topic = out_conn.execute(
            "SELECT COUNT(*) FROM vec_questions WHERE COALESCE(topic,'')=''").fetchone()[0]
        empty_qtype = out_conn.execute(
            "SELECT COUNT(*) FROM vec_questions WHERE COALESCE(qtype,'')=''").fetchone()[0]
        empty_key = out_conn.execute(
            "SELECT COUNT(*) FROM vec_questions WHERE COALESCE(q_key,'')=''").fetchone()[0]
        if meta_bad:
            fails.append({"kind": "vec_metadata_mismatch", "rows": meta_bad})
        if empty_topic or empty_qtype or empty_key:
            fails.append({"kind": "vec_metadata_empty", "topic": empty_topic,
                          "qtype": empty_qtype, "q_key": empty_key})
    if n_fts != n_q or fts_ids != q_ids:
        fails.append({"kind": "fts_mismatch", "questions": n_q, "fts": n_fts,
                      "rowid_diff": len(q_ids ^ fts_ids)})
    probe: dict | None = None
    if n_fts == n_q and fts_ids == q_ids:
        # 行集只证明"索引里有这个 qid"，不证明索引词项是现行正文；抽样 MATCH 补上内容维度。
        probe = _fts_content_probe(out_conn, sorted(q_ids))
        if probe["misses"]:
            fails.append({"kind": "fts_content_mismatch",
                          "checked": probe["checked"],
                          "misses": len(probe["misses"]),
                          "samples": probe["misses"][:5],
                          "note": "抽样 qid 的现行题干/答案词元在 FTS 索引中查不到："
                                  "正文已改但索引未重建，需重建检索库"})
    state = "PASS" if not fails else "FAIL"
    detail = {"questions": n_q, "vec": n_vec, "fts": n_fts,
              "vec_metadata": sorted(need & cols)}
    if probe is not None:
        detail["fts_probe_checked"] = probe["checked"]
        detail["fts_probe_misses"] = len(probe["misses"])
        if probe.get("skipped"):
            detail["fts_probe_skipped"] = probe["skipped"]
    return _gate("G4", "索引一致性", "硬", state, fails, detail, sql)


# ---------------- G5 台账-磁盘一致 ----------------
MAX_CHAIN = 3


def _successor_rows(kb_conn, target: dict) -> tuple[str, list]:
    """converted_to 目标 → (解析方式, 候选行列表)。候选多于 1 条即无法判定。"""
    digest = target.get("hash")
    if digest:
        row = kb_conn.execute(
            "SELECT doc_hash, status, note, file_name FROM source_documents WHERE doc_hash=?",
            (digest,)).fetchone()
        return "hash", ([row] if row else [])
    name = target.get("name")
    if not name:
        return "none", []
    if target.get("dir") is not None:
        return "dir", kb_conn.execute(
            "SELECT doc_hash, status, note, file_name FROM source_documents "
            "WHERE file_name=? AND dir_path=?", (name, target["dir"])).fetchall()
    return "name", kb_conn.execute(
        "SELECT doc_hash, status, note, file_name FROM source_documents "
        "WHERE file_name=?", (name,)).fetchall()


def _successor_row(kb_conn, target: dict) -> tuple[dict | None, str]:
    """converted_to 目标 → (台账后继行, 失败原因)。

    新格式带 hash：`<dir>/<name>#<docx_hash>`，hash 就是 docx 记录的 doc_hash，
    直接按 doc_hash 命中，比"文件名 + 目录"更硬（同名不同目录不会被误认）。
    旧格式裸 `<name>`（T19）：只能按文件名找；同名多条时**不能**随便挑一条，
    否则 G5 会因为别的目录里同名文件合格而假过——按 `ambiguous` 判无法解析。
    """
    how, rows = _successor_rows(kb_conn, target)
    if how == "none":
        return None, "no_target_name"
    if not rows:
        return None, "missing"
    if len(rows) > 1:
        return None, "ambiguous"          # 裸格式同名多份，无法确认是哪一条后继
    good = [r for r in rows if r["status"] in status.SUCCESSOR_OK]
    if good:
        return good[0], ""
    # 只有被退役的候选——可能是一条接替链（.doc → .docx → .pdf），继续往下追
    return rows[0], ""


def converted_target_reason(kb_conn, target: dict, depth: int = 0) -> str:
    """后继能解析到有效态返回空串，否则返回失败原因（供 G5 明细用）。"""
    row, why = _successor_row(kb_conn, target)
    if row is None:
        return why
    if row["status"] in status.SUCCESSOR_OK:
        return ""
    if row["status"] not in (status.SUPERSEDED,) or depth >= MAX_CHAIN:
        return f"chain_unsolved:{row['status']}"
    nxt = events.converted_targets(kb_conn, row["doc_hash"], row["note"])
    if not nxt:
        return "chain_no_target"
    reasons = [converted_target_reason(kb_conn, t, depth + 1) for t in nxt]
    return "" if any(not r for r in reasons) else reasons[0]


def converted_target_ok(kb_conn, target: dict, depth: int = 0) -> bool:
    """后继记录存在且最终落在有效态（允许有限跳数的接替链）。"""
    return not converted_target_reason(kb_conn, target, depth)


def audit_converted(kb_conn) -> list[dict]:
    """盘点全库 superseded 行的 converted_to 是否都能解析到有效后继（`--audit-converted`）。"""
    out = []
    for r in kb_conn.execute(
            "SELECT doc_hash, file_name, dir_path, note FROM source_documents "
            f"WHERE status='{status.SUPERSEDED}' ORDER BY dir_path, file_name").fetchall():
        targets = events.converted_targets(kb_conn, r["doc_hash"], r["note"])
        out.append({
            "doc_hash": r["doc_hash"],
            "rel": f"{r['dir_path']}/{r['file_name']}" if r["dir_path"] else r["file_name"],
            "targets": targets,
            "resolved": bool(targets) and all(converted_target_ok(kb_conn, t) for t in targets),
            "legacy": any(not t.get("hash") for t in targets),
            "no_target": not targets,
        })
    return out


def _trace_ok(note: str, rel: str, retire_rels: set[str], retire_names: set[str]) -> bool:
    """退役留痕判定：必须是可核对的记录，不是"note 非空即过"。

    接受：converted_to 事件/子串、明确的退役/物理删除/移出语料根措辞、retire_log 的**完整相对路径**。
    retire_log 只有文件名时（老格式）才退回同名匹配；通用文件名（README.md）不再单独放行。
    """
    text = (note or "").strip()
    markers = ("converted_to", "退役", "物理删除", "移出语料根", "quarantine", "superseded",
               "乱码", "替代")
    if text and any(k in text for k in markers):
        return True
    rel_posix = rel.replace("\\", "/")
    if rel_posix in retire_rels:
        return True
    return bool(retire_names) and not retire_rels and Path(rel_posix).name in retire_names


def g5_disk(kb_conn, corpus_root: Path, build_dir: Path) -> dict:
    """classified 在盘；superseded 在 99 区或已删且留痕；99 区每件在台账。

    converted_to 校验（T12/T19）：读 `document_events`，老库退回 note 子串；
    新格式按 hash 精确命中后继记录，历史裸格式按文件名解析——两者都必须落到
    有效态（非 absent/superseded/quarantined）或一条有限的接替链末端。
    """
    sql = ("classified: src_path exists; superseded: dir_path LIKE '99-%' OR 留痕(note/retire_log); "
           "converted_to: 后继记录存在且未退役; "
           "99区: sha256(file)[:16] ∈ source_documents.doc_hash")
    fails = []
    retire_names: set[str] = set()
    retire_rels: set[str] = set()
    retire_log = build_dir / "retire_log.csv"
    if retire_log.exists():
        with retire_log.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.reader(f):
                if len(row) >= 3 and row[2].strip():
                    retire_names.add(Path(row[2].strip()).name)
                if len(row) >= 4 and row[3].strip():
                    retire_rels.add(row[3].strip().replace("\\", "/"))

    legacy_checked = 0
    for r in kb_conn.execute(
            "SELECT doc_hash, file_name, dir_path, src_path, status, note "
            f"FROM source_documents WHERE status IN {status.sql_in(status.G5_SCAN)}").fetchall():
        src = Path(r["src_path"]) if (r["src_path"] or "").strip() else None
        rel = f"{r['dir_path']}/{r['file_name']}" if r["dir_path"] else r["file_name"]
        if r["status"] in (status.CLASSIFIED, status.PROCESSING, status.PROCESSED):
            # Path("") == Path(".")，空 src_path 会被 exists() 判成"在盘"——必须先判空
            if src is None or not src.exists():
                fails.append({"kind": "classified_src_missing", "rel": r["file_name"]})
            continue
        # superseded：在盘则须在 99 区，或 note 有留痕（converted_to 原地转换 /
        # review_cli 退役确认——"已退役待物理清理"是合法中间态，docs/15 G5 意图=有记录即过）；
        # 不在盘则同样须有留痕（note / retire_log）。
        # converted_to 额外校验后继记录：否则"原 .doc 已 superseded、docx 根本没入库"，
        # purge 的 superseded_no_replacement 会虚高。
        targets = events.converted_targets(kb_conn, r["doc_hash"], r["note"])
        for t in targets:
            if t.get("hash"):
                legacy = False
            else:
                legacy = True
                legacy_checked += 1
            why = converted_target_reason(kb_conn, t)
            if why:
                fails.append({"kind": "converted_target_missing", "rel": r["file_name"],
                              "target": t, "legacy": legacy, "why": why})
        if src is not None and src.exists():
            in_99 = (r["dir_path"] or "").startswith(config.QUARANTINE_PREFIX) \
                    or config.QUARANTINE_PREFIX in str(src)
            if not (in_99 or _trace_ok(r["note"], rel, retire_rels, retire_names)):
                fails.append({"kind": "superseded_not_quarantined", "rel": r["file_name"]})
        elif not _trace_ok(r["note"], rel, retire_rels, retire_names):
            fails.append({"kind": "superseded_no_trace", "rel": r["file_name"]})

    q_dir = corpus_root / config.QUARANTINE_PREFIX
    if q_dir.exists():
        known = {r[0] for r in kb_conn.execute("SELECT doc_hash FROM source_documents")}
        for p in q_dir.rglob("*"):
            if not p.is_file():
                continue
            rel99 = p.relative_to(corpus_root).as_posix()
            if rel99 in retire_rels:
                continue          # 退役 md 镜像（retire_log 完整路径留痕，台账不登记派生件）
            if p.name in retire_names and not retire_rels:
                continue          # 老格式只有文件名，才允许按名放行
            if hashing.sha256_file(p)[:16] not in known:
                fails.append({"kind": "orphan_in_99", "rel": rel99})
    state = "PASS" if not fails else "FAIL"
    return _gate("G5", "台账-磁盘一致", "硬", state, fails,
                 {"retire_log_rows": len(retire_names), "legacy_converted_checked": legacy_checked},
                 sql)


# ---------------- G6 打标质量 ----------------
G6_QTYPES = labelspec.qtypes()      # T21：枚举单一来源（meta/label_schema.yaml）


def _json_list_ok(raw, allowed: tuple[str, ...], cap: int) -> bool:
    """多选列校验：空/None 放行（历史行没有该维度），有值则必须是 allowed 内的 JSON 数组且不超上限。"""
    if raw is None or raw == "":
        return True
    try:
        vals = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(vals, list) or len(vals) > cap:
        return False
    return all(isinstance(v, str) and v in allowed for v in vals)


def g6_label(kb_conn) -> dict:
    """打标质量（docs/15 §2 G6，2026-11-17 落地；T21 扩维度）。

    staging 无行 → SKIP（打标未启用）；有行则：
      硬指标（FAIL 阻断 merge）：schema 合格率 ≥ 0.95——
        topic 非空且 ≤40 字、qtype ∈ 枚举、difficulty ∈ 1-5、tags 可解析为 JSON 数组；
        T21 新维度：position ∈ 岗位枚举（≤2）、quality ∈ 质量枚举（≤3）、
        canonical_q 非空且 ≤60 字——**只在有值时校验**（历史 staging 行没有这些列）。
      软指标（WARN 记录）：staging.topic 分布相对 questions 现有分布漂移——
        新 topic（现有库未出现过的主题）占比 > 15% → WARN（可能是打标跑偏，人工抽查）；
        T21 新维度覆盖率与标签归一命中数进 detail（可见、不阻断）。
    人工抽检环节（≥0.8 准确率）由 `batch_label --sample 50` 出清单人工核，无 ground truth 不自动判。
    """
    sql = ("SELECT COUNT(*) FROM labels_staging; "
           "-- 合格: topic非空<=40字 AND qtype∈枚举 AND difficulty∈1..5 AND tags为JSON数组 "
           "AND position/quality 有值时合法 AND canonical_q 有值时<=60字")
    n = kb_conn.execute("SELECT COUNT(*) FROM labels_staging").fetchone()[0]
    if n == 0:
        return _gate("G6", "打标质量", LEVEL_HARD, "SKIP", [],
                     {"staged": 0, "note": "labels_staging 为空（打标未跑或已 merge）"}, sql)
    rows = kb_conn.execute(
        "SELECT s.topic, s.qtype, s.difficulty, s.tags, s.position, s.quality, "
        "       s.canonical_q, s.tag_norm_hits FROM labels_staging s").fetchall()
    pos_vals = labelspec.positions()
    qual_vals = labelspec.quality_flags()
    pos_cap = int(labelspec.field("position").get("max_items") or 2)
    qual_cap = int(labelspec.field("quality").get("max_items") or 3)
    canon_max = labelspec.canonical_max_len()
    bad = []
    canon_filled = pos_filled = qual_filled = 0
    norm_hits = 0
    for r in rows:
        why = []
        if not (r["topic"] or "").strip() or len(r["topic"]) > 40:
            why.append("topic")
        if r["qtype"] not in G6_QTYPES:
            why.append("qtype")
        if not isinstance(r["difficulty"], int) or not 1 <= r["difficulty"] <= 5:
            why.append("difficulty")
        try:
            tags = json.loads(r["tags"] or "[]")
            if not isinstance(tags, list):
                why.append("tags")
        except json.JSONDecodeError:
            why.append("tags")
        if not _json_list_ok(r["position"], pos_vals, pos_cap):
            why.append("position")
        if not _json_list_ok(r["quality"], qual_vals, qual_cap):
            why.append("quality")
        canon = (r["canonical_q"] or "").strip()
        if r["canonical_q"] is not None and (not canon or len(canon) > canon_max):
            why.append("canonical_q")
        if canon:
            canon_filled += 1
        if r["position"]:
            pos_filled += 1
        if r["quality"]:
            qual_filled += 1
        norm_hits += int(r["tag_norm_hits"] or 0)
        if why:
            bad.append({"topic": r["topic"], "qtype": r["qtype"],
                        "difficulty": r["difficulty"], "bad_fields": why})
    ok_rate = 1 - len(bad) / n

    # 软指标：新 topic 占比。基线优先用封闭词表（批次三 R2，2026-11-19）——词表封闭后
    # drift 捕捉的是 prompt 锁失败（词表外主题漏网）；词表不可用退回 questions 现有分布。
    known = set(topic_vocab())
    vocab_unavailable = not known
    if known:
        drift_baseline = "vocab"
    else:
        known = {r[0] for r in kb_conn.execute(
            "SELECT DISTINCT topic FROM questions WHERE topic IS NOT NULL AND topic != ''")}
        drift_baseline = "questions"
    if known:
        new_topics = {r["topic"] for r in rows if (r["topic"] or "").strip()} - known
        n_new = sum(1 for r in rows if (r["topic"] or "").strip() in new_topics)
        drift = n_new / n
    else:
        # F8/bug1（2026-11-19）：首批打标时 questions 的 topic 必然全空（无基线），
        # 漂移指标无意义——原实现此时 drift=1.0 必 WARN，属误报。跳过并留痕。
        drift = 0.0
        drift_baseline = "none(首批)"

    fails = []
    state = "PASS"
    if ok_rate < 0.95:
        state = "FAIL"
        fails.extend(bad[:20])
        fails.append({"kind": "schema_ok_rate", "ok_rate": round(ok_rate, 4),
                      "threshold": 0.95, "bad_total": len(bad)})
    elif drift > 0.15:
        state = "WARN"
        fails.append({"kind": "topic_drift", "new_topic_ratio": round(drift, 4),
                      "new_topics": sorted(new_topics)[:10],
                      "note": "新主题占比偏高——--sample 50 人工抽查后再 merge"})
    if vocab_unavailable:
        # 词表为空 = 词表外校验整段失效（labelspec `if vocab and ...`），此时 drift 只能退回
        # questions 分布，判不出"模型写了词表外主题"。门禁不能在这种状态下给 PASS/WARN
        # 放行 merge（2026-12-10 评审 S3）。
        state = "FAIL"
        fails.append({"kind": "vocab_unavailable",
                      "note": "封闭词表不可用（meta/topic_rules.yaml 缺失/损坏或 PyYAML 不可用）："
                              "词表外 topic 不会被归一，drift 退回 questions 分布无判别力；"
                              "先修复词表再 merge"})
    return _gate("G6", "打标质量", LEVEL_HARD, state, fails,
                 {"staged": n, "ok_rate": round(ok_rate, 4),
                  "new_topic_ratio": round(drift, 4),
                  "drift_baseline": drift_baseline,
                  "coverage": {"canonical_q": canon_filled / n,
                               "position": pos_filled / n,
                               "quality": qual_filled / n},
                  "tag_norm_hits": norm_hits}, sql)


G6B_MIN_N = 50          # 抽检样本小于 50 时点估计没有统计效力（n=20/acc=.70 有 ~24% 概率观测≥.8）
G6B_WEAK_MIN_N = 5      # 主题样本 <5 不进 weak_topics，避免 1 条错就触发 --review
G6B_WEAK_MIN_N_STRICT = 8   # 证据更硬的一档：只作参考，不驱动 --review（docs/68 §7.2 双报）
G6B_BIAS_MIN_N = 10     # 盲标/三态样本都不到 10 条时不做锚定偏差校正（估计量噪声太大）
G6B_ORPHAN_MAX_RATIO = 0.05   # 孤儿金标占比超过 5% 就 WARN：金标池开始与库脱钩（T94）
G6B_ORPHAN_MIN_N = 5          # 少于 5 条不告警——小样本里 1 条孤儿就能顶到 5% 以上


def _wilson_lower(k: int, n: int, z: float = 1.96) -> float:
    """二项比例 Wilson 置信下界（95%）。点估计过线但下界过低时只记为风险，不单独挡门。"""
    if n <= 0:
        return 0.0
    p = k / n
    d = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return max(0.0, (centre - margin) / d)


def _wilson_upper(k: int, n: int, z: float = 1.96) -> float:
    """二项比例 Wilson 置信上界（95%）——与 `_wilson_lower` 成对，报告里给出完整区间。"""
    if n <= 0:
        return 1.0
    p = k / n
    d = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return min(1.0, (centre + margin) / d)


def _hashes_with_conflicting_labels(conn, hashes) -> list[str]:
    """这些 hash 里，`questions` 的多行拷贝是否给出不同 (topic,qtype,difficulty)。

    T95：`questions` 按文档存，同一 `q_norm_hash` 可能来自多篇 md 且标签分叉（生产实测
    12,162 个 hash 里 674 组矛盾）。取最小 qid 那行是**确定**的，但"这道题的预测"本身
    不唯一，报告里必须能看见，否则读数被误当成与取样无关的真值。
    """
    hashes = [h for h in hashes if h]
    if not hashes:
        return []
    out: list[str] = []
    uniq = list(dict.fromkeys(hashes))
    for i in range(0, len(uniq), 400):          # 避开 SQLite 变量上限
        chunk = uniq[i:i + 400]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT q_norm_hash FROM questions WHERE q_norm_hash IN "
            f"({ph}) AND topic IS NOT NULL AND topic != '' "
            "GROUP BY q_norm_hash HAVING COUNT(DISTINCT "
            "COALESCE(topic,'') || '|' || COALESCE(qtype,'') || '|' || "
            "COALESCE(CAST(difficulty AS TEXT),'')) > 1", chunk).fetchall()
        out.extend(r[0] for r in rows)
    return sorted(out)


def _golden_orphan_hashes(conn, staging_hashes=()) -> list[str]:
    """金标里那些在 `questions`/`staging` 都找不到对应行的 hash（T94）。

    这些金标不计入 `matched`/`n`，却也不是"标错了"——它们是换库、改切题或 hash 口径变动
    留下的悬空引用。原本静默消失，分母被悄悄缩小而没人知道；现在单列计数，占比超阈值
    就 WARN（不 FAIL：孤儿不改变已判样本的对错，只影响"这批金标还能用多久"。
    """
    try:
        rows = conn.execute(
            "SELECT DISTINCT q_norm_hash FROM golden_labels "
            "WHERE q_norm_hash IS NOT NULL AND q_norm_hash != ''").fetchall()
    except Exception:                      # 老库/无表：交给调用方的 SKIP 分支
        return []
    gold = [r[0] for r in rows]
    if not gold:
        return []
    known = set(staging_hashes)
    for i in range(0, len(gold), 400):     # 避开 SQLite 变量上限
        chunk = gold[i:i + 400]
        ph = ",".join("?" for _ in chunk)
        known.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT q_norm_hash FROM questions WHERE q_norm_hash IN ({ph})",
            chunk).fetchall())
    return sorted(h for h in gold if h not in known)


def _golden_human_confirmed(kb_conn, cols) -> dict:
    """028：人工确认留痕的覆盖计数（只报数，不改判）。

    `annotator` 是"谁写库"，历史批次全为 `assistant-review`；人工复核过的行靠
    `human_confirmed_at` 区分。老库没有这两列时按 0 报，不炸门禁。
    """
    if not {"human_confirmed_at", "human_confirmer"} <= set(cols or ()):
        return {"confirmed": 0}
    import sqlite3
    try:
        n = kb_conn.execute(
            "SELECT COUNT(*) FROM golden_labels WHERE human_confirmed_at IS NOT NULL"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return {"confirmed": 0}
    return {"confirmed": n}


def g6b_golden(kb_conn) -> dict:
    """G6b 金标抽检（批次二 G3，2026-11-19——docs/15 G6 规格"抽检 50 题准确率 ≥0.8"
    从人工环节变自动门禁）。

    golden_labels 无表 → SKIP（金标未启用）；无行 → SKIP（还没做金标）。
    比对对象是 **staging ∪ questions**（按 hash 去重、同 hash 优先 staging）：
    只认 staging，merge 后 staging 清空就永远 WARN；只认 questions，当前批次里重标的题
    没人判。旧实现"staging 有交集就用 staging"，只要批次里**碰巧有 1 条金标题**，n 就从
    全量塌到个位数 → 落入样本不足 → WARN，门禁静默失效（docs/68 §6.3④）。
    `matched < G6B_MIN_N(50)` → WARN（样本不足，未判，不挡 merge，但必须显式可见——
    SKIP 会被读成"通过"）；`topic_acc < 0.8` → FAIL（阻断 merge）。
    qtype/difficulty 准确率只记录不设阈（docs/13 L6 旧口径 ≥70% 仅供参考）。

    detail 带：weak_topics（acc<0.8 且样本 ≥5 的金标主题，批次三 --review 的复核目标）、
    weak_topics_strict（样本 ≥8 的更硬一档，仅参考）、混淆矩阵 matrix[gold][pred]、
    source=staging|questions|staging+questions、n_by_source（按抽样框分列）、
    topic_acc 的 95% 区间与 provisional 标记、以及盲标子集的锚定偏差检查。"""
    import sqlite3
    sql = ("SELECT g.topic_gold, q.topic FROM golden_labels g "
           "JOIN questions q ON q.q_norm_hash=g.q_norm_hash")
    try:
        n_gold = kb_conn.execute("SELECT COUNT(*) FROM golden_labels").fetchone()[0]
    except sqlite3.OperationalError:
        return _gate("G6b", "金标抽检", "硬", "SKIP", [],
                     {"note": "golden_labels 表不存在（008 迁移未应用）"}, sql)
    if n_gold == 0:
        return _gate("G6b", "金标抽检", "硬", "SKIP", [],
                     {"golden": 0, "note": "golden_labels 无行——先 --golden-sample/--golden-load"}, sql)
    # 026 之前的老库没有来源/标注方式三列：按"直接填 gold、非盲标"降级，不让门禁炸在缺列上。
    cols = {r[1] for r in kb_conn.execute("PRAGMA table_info(golden_labels)")}
    prov = ("g.sample_source, g.verdict, g.blind"
            if {"sample_source", "verdict", "blind"} <= cols
            else "'' AS sample_source, 'gold' AS verdict, 0 AS blind")
    # 候选 #60：staging 侧只计 **merge 合格** 样本——qid 在当前 questions 里、
    # 题干 hash 一致（历史 NULL 行按 qid 放行，与 merge 孤儿口径一致）、
    # 且 review_state 不是 disagree/pending。孤儿行/待复核行不得给准确率凑分。
    staging_rows = kb_conn.execute(
        f"SELECT g.q_norm_hash, g.topic_gold, g.qtype_gold, g.difficulty_gold, {prov}, "
        "       s.topic, s.qtype, s.difficulty "
        "FROM golden_labels g JOIN labels_staging s ON s.q_norm_hash=g.q_norm_hash "
        "JOIN questions q ON q.qid=s.qid AND q.q_norm_hash=s.q_norm_hash "
        "WHERE s.review_state IS NOT 'disagree' AND s.review_state IS NOT 'pending' "
        # T95：同 hash 多行时"取哪一行"必须确定——按 qid 升序，去重逻辑取首行。
        "ORDER BY s.qid").fetchall()
    try:
        q_rows = kb_conn.execute(
            f"SELECT g.q_norm_hash, g.topic_gold, g.qtype_gold, g.difficulty_gold, {prov}, "
            "       q.topic, q.qtype, q.difficulty "
            "FROM golden_labels g JOIN questions q ON q.q_norm_hash=g.q_norm_hash "
            # 没打过 topic 的题在库里等于"未打标"，拿它当预测会把准确率算成错——
            # staging 侧被 pending/disagree 排除的题也走这里，不能拿 NULL 顶数。
            "WHERE q.topic IS NOT NULL AND q.topic != '' "
            "ORDER BY q.qid").fetchall()
    except sqlite3.OperationalError:      # 老库无 q_norm_hash 列 → 保持原语义（无交集）
        q_rows = []
    n_staging = len({r["q_norm_hash"] for r in staging_rows})
    n_questions = len({r["q_norm_hash"] for r in q_rows})
    staging_hashes = {r["q_norm_hash"] for r in staging_rows}
    rows = list(staging_rows) + [r for r in q_rows if r["q_norm_hash"] not in staging_hashes]
    source = ("staging+questions" if staging_rows and q_rows
              else "staging" if staging_rows else "questions")
    # 同 hash 的多份拷贝（同一题出现在多篇源文档）算一次抽检：否则重复行把 n 放大、
    # 让置信区间与准确率都失去统计意义（2026-11-24：60 条金标被 149 行拷贝撑到 149）。
    # 每 hash 取一条；SQL 已按 qid 排序，这里"先到先得"即**最小 qid** 那一行（T95：
    # 原先 `LIMIT 1`/无序扫描的取值依赖查询计划，同一份库可能给出不同预测）。
    uniq: dict[str, object] = {}
    for r in rows:
        cur = uniq.get(r["q_norm_hash"])
        if cur is None or (not cur["topic"] and r["topic"]):
            uniq[r["q_norm_hash"]] = r
    rows = list(uniq.values())
    # T95：同 hash 多行且标签互相矛盾时，"这道题的预测"本身没有唯一答案——
    # 门禁不因此改判（否则会变成"把不确定样本剔出分母换好看读数"），但必须可见。
    conflicted = _hashes_with_conflicting_labels(kb_conn, list(uniq))
    # T94：金标里在 questions/staging 都找不到行的 hash——不进分母，但不能无声无息。
    orphan = _golden_orphan_hashes(kb_conn, staging_hashes)
    n = len(rows)
    if n == 0:
        return _gate("G6b", "金标抽检", "硬", "WARN", [],
                     {"golden": n_gold, "matched": 0,
                      "golden_orphan": len(orphan),
                      "golden_orphan_hashes": orphan[:10],
                      "note": "金标与 staging/questions 均无交集——样本不足，未判"},
                     sql)
    if n < G6B_MIN_N:
        return _gate("G6b", "金标抽检", "硬", "WARN", [],
                     {"golden": n_gold, "matched": n, "source": source,
                      "golden_orphan": len(orphan),
                      "golden_orphan_hashes": orphan[:10],
                      "hash_conflict": len(conflicted),
                      "hash_conflict_qids": conflicted[:10],
                      "note": f"样本 {n} < {G6B_MIN_N} 不足以判准确率——样本不足，未判（不等于通过）"},
                     sql)
    # 维度级口径：`topic_gold` 为空的行是"这一维没人判"（028 起 loader 允许只判 qtype/
    # difficulty 的行入库），拿它当分母等于按"预测≠空串"判错——凭空压低准确率。
    # qtype/difficulty 一直是 `if r["qtype_gold"]` 过滤的，topic 必须同口径（2026-12-15）。
    # 样本量仍按 matched 计：剔出分母只影响"判了多少条"，不影响"抽了多少条"的可见性。
    topic_judged = [r for r in rows if r["topic_gold"]]
    n_topic_unjudged = n - len(topic_judged)
    from mianjing_kb.kb.vocab import topic_family_root

    def _eq(gold, pred):
        """同族视为一致：产品级 topic 与所属组级 topic 只是粗细口径不同，不是标错。"""
        return topic_family_root(gold) == topic_family_root(pred)

    # 严格同名口径（exact）就是主题准确率本身；同族宽松口径另算 family_acc
    n_exact = sum(1 for r in topic_judged if (r["topic"] or "") == r["topic_gold"])
    n_judged = len(topic_judged)
    topic_acc = (n_exact / n_judged) if n_judged else None
    topic_lb = _wilson_lower(n_exact, n_judged) if n_judged else 0.0
    qt = [r for r in rows if r["qtype_gold"]]
    qtype_acc = (sum(1 for r in qt if r["qtype"] == r["qtype_gold"]) / len(qt)) if qt else None
    df = [r for r in rows if r["difficulty_gold"]]
    diff_acc = (sum(1 for r in df if r["difficulty"] == r["difficulty_gold"]) / len(df)) if df else None
    by_topic: dict[str, list[bool]] = {}
    matrix: dict[str, dict[str, int]] = {}
    matrix_family: dict[str, dict[str, str]] = {}
    for r in topic_judged:
        ok = _eq(r["topic_gold"], r["topic"])
        by_topic.setdefault(r["topic_gold"], []).append(
            (r["topic"] or "") == r["topic_gold"])
        matrix.setdefault(r["topic_gold"], {})
        matrix[r["topic_gold"]][r["topic"]] = matrix[r["topic_gold"]].get(r["topic"], 0) + 1
        # 矩阵里同一个 (gold,pred) 可能有的算对、有的算错（族谱只影响判定），单列标注同族关系
        matrix_family.setdefault(r["topic_gold"], {})[r["topic"]] = (
            "same_family" if ok else "different")
    n_family = sum(1 for r in topic_judged if _eq(r["topic_gold"], r["topic"]))
    family_acc = (n_family / n_judged) if n_judged else None
    # docs/68 §9.9（C）：同 hash 分叉组的金标不进主读数（预测取最小 qid 那行本身没有唯一答案），
    # 但**不能靠剔样本换好看数字**——所以主读数口径不变，另算一份"剔掉分叉组"的敏感性读数。
    conflict_set = set(conflicted)
    sens_rows = [r for r in topic_judged if r["q_norm_hash"] not in conflict_set]
    sensitivity = None
    if conflict_set and sens_rows:
        n_sens_ok = sum(1 for r in sens_rows if (r["topic"] or "") == r["topic_gold"])
        sensitivity = {"excluded": n_judged - len(sens_rows), "n": len(sens_rows),
                       "topic_acc": round(n_sens_ok / len(sens_rows), 4),
                       "note": "剔掉同 hash 分叉组后的敏感性读数，仅参考；门禁与主读数仍用全样本口径"}
    by_topic_fam: dict[str, list[bool]] = {}
    for r in topic_judged:
        by_topic_fam.setdefault(r["topic_gold"], []).append(_eq(r["topic_gold"], r["topic"]))

    def _weak(min_n: int) -> list[str]:
        return sorted(t for t, oks in by_topic.items()
                      if len(oks) >= min_n and sum(oks) / len(oks) < 0.8)

    weak = _weak(G6B_WEAK_MIN_N)            # 沿用现行：驱动批次三 --review 的复核目标
    weak_strict = _weak(G6B_WEAK_MIN_N_STRICT)   # 证据更硬的一档，仅参考（docs/68 §7.2）
    weak_detail = [{"topic": t, "n": len(by_topic[t]),
                    "acc_exact": round(sum(by_topic[t]) / len(by_topic[t]), 4),
                    "acc_family": round(sum(by_topic_fam[t]) / len(by_topic_fam[t]), 4)}
                   for t in weak]
    n_by_source: dict[str, int] = {}
    for r in rows:
        key = r["sample_source"] or "legacy"
        n_by_source[key] = n_by_source.get(key, 0) + 1
    # 锚定偏差（docs/68 §6.3⑤）：三态标注的 agree 是"确认预测"，人看着预测点同意会偏高。
    # 盲标子集（标注时没见过预测）的一致率 p_blind 是无偏估计；非盲标三态行的 agree 率 a_nb
    # 若显著**高于** p_blind，差值就是"人没抓出来的错"，按非盲标条数折算后从命中数里扣掉。
    # 门禁仍判 topic_acc——n_blind 只有几十条时校正量本身噪声就大，不拿它新增 FAIL。
    blind = [r for r in topic_judged if r["blind"]]
    verdict_rows = [r for r in topic_judged
                    if r["verdict"] in ("agree", "disagree") and not r["blind"]]
    if len(blind) >= G6B_BIAS_MIN_N and len(verdict_rows) >= G6B_BIAS_MIN_N:
        p_blind = sum(1 for r in blind if (r["topic"] or "") == r["topic_gold"]) / len(blind)
        a_nb = sum(1 for r in verdict_rows if r["verdict"] == "agree") / len(verdict_rows)
        se = (p_blind * (1 - p_blind) / len(blind)) ** 0.5
        missed = max(0.0, a_nb - p_blind) * len(verdict_rows)
        bias = {"n_blind": len(blind), "acc_blind": round(p_blind, 4),
                "n_verdict": len(verdict_rows), "acc_agree": round(a_nb, 4),
                "bias_detected": bool(a_nb - p_blind > se),
                "acc_corrected": round(max(0.0, (n_exact - missed) / n_judged), 4),
                "note": "非盲标 agree 率显著高于盲标一致率即疑似锚定偏差；"
                        "acc_corrected 仅参考，门禁仍判 topic_acc"}
    else:
        bias = {"n_blind": len(blind), "n_verdict": len(verdict_rows),
                "bias_detected": False, "acc_corrected": None,
                "note": f"盲标或三态样本不足 {G6B_BIAS_MIN_N} 条，不做锚定偏差校正"}
    topic_ub = _wilson_upper(n_exact, n_judged) if n_judged else 0.0
    provisional = bool(topic_acc is None or topic_lb < 0.75 or bias["bias_detected"])
    orphan_ratio = (len(orphan) / n_gold) if n_gold else 0.0
    orphan_warn = len(orphan) >= G6B_ORPHAN_MIN_N and orphan_ratio > G6B_ORPHAN_MAX_RATIO
    human_confirmed = _golden_human_confirmed(kb_conn, cols)
    fails, state = [], "PASS"
    if topic_acc is None:
        # 全部匹配行的 topic 都没人判（只判了 qtype/difficulty）→ 判不了，不是通过
        state = "WARN"
    elif topic_acc < 0.8:
        state = "FAIL"
        fails.append({"kind": "golden_topic_acc", "topic_acc": round(topic_acc, 4),
                      "threshold": 0.8, "weak_topics": weak})
    elif orphan_warn:
        state = "WARN"          # 不阻断 merge：孤儿只说明金标池在脱钩，不改变已判样本的对错
    return _gate("G6b", "金标抽检", "硬", state, fails,
                 {"golden": n_gold, "matched": n, "source": source,
                  "n_staging": n_staging, "n_questions": n_questions,
                  "n_by_source": n_by_source,
                  "topic_judged": n_judged,
                  "topic_unjudged": n_topic_unjudged,
                  "topic_unjudged_note": "这些金标只判了 qtype/difficulty，topic 未判——"
                                         "不进 topic 准确率分母（同 qtype/difficulty 口径）",
                  "topic_acc": (round(topic_acc, 4) if topic_acc is not None else None),
                  "topic_acc_lower95": round(topic_lb, 4),
                  "topic_acc_upper95": round(topic_ub, 4),
                  "provisional": provisional,
                  "provisional_note": "下界 <0.75 或检出锚定偏差时为 true——结论只够用于"
                                      "阻断决策，不作为质量证明（docs/68 §6.5）",
                  "topic_acc_family": (round(family_acc, 4) if family_acc is not None else None),
                  "topic_acc_family_note": "同族（产品级 vs 组级）也算对的口径，仅参考；门禁判 topic_acc",
                  "human_confirmed": human_confirmed["confirmed"],
                  "human_confirmed_note": "有 human_confirmed_at 的金标行数（028 起可留痕）；"
                                          "0 表示库里只有 agent 产出、没有人确认过",
                  "weak_min_n": {"base": G6B_WEAK_MIN_N, "strict": G6B_WEAK_MIN_N_STRICT},
                  "qtype_acc": round(qtype_acc, 4) if qtype_acc is not None else None,
                  "difficulty_acc": round(diff_acc, 4) if diff_acc is not None else None,
                  "weak_topics": weak, "weak_topics_strict": weak_strict,
                  "weak_topics_detail": weak_detail,
                  "hash_conflict": len(conflicted),
                  "hash_conflict_qids": conflicted[:10],
                  "hash_conflict_note": "同 hash 的多份拷贝标签互相矛盾：上面的预测取最小 qid 那行，"
                                        "这些题的准确率取决于取哪一行（docs/68 §9.3①/T95）",
                  "topic_acc_sensitivity": sensitivity,
                  "golden_orphan": len(orphan),
                  "golden_orphan_hashes": orphan[:10],
                  "golden_orphan_ratio": round(orphan_ratio, 4),
                  "golden_orphan_note": "这些金标在 questions/staging 里没有对应行，不计入 n 也不判对错——"
                                        f"占比 >{G6B_ORPHAN_MAX_RATIO:.0%} 且 ≥{G6B_ORPHAN_MIN_N} 条时 WARN",
                  "bias": bias,
                  "matrix": matrix,
                  "matrix_family": matrix_family}, sql)


def g8_single_identity(out_conn) -> dict:
    """G8 单身份（硬，P0-1）：有源回链的 md 产物，其 `md-mirror:` 身份下不得再有题行。

    判定：`doc_contents` 里 `doc_hash IS NOT NULL` 的每一行（= 能回链到源文档的产物），
    若 `questions` 仍有 `doc_hash = mirror_hash` 的行 → 说明这份原文又被镜像身份抽了一遍，
    题数/见证数会双份放大（`docs/27` P0-1）。
    正常态：一个源只有一种身份，mirror_rows 全为 0；孤儿 md（doc_hash IS NULL）不在判据内。
    """
    sql = ("SELECT dc.md_rel, dc.doc_hash, dc.mirror_hash, "
           " (SELECT COUNT(*) FROM questions q WHERE q.doc_hash=dc.mirror_hash) AS mirror_rows, "
           " (SELECT COUNT(*) FROM questions q WHERE q.doc_hash=dc.doc_hash) AS source_rows "
           "FROM doc_contents dc WHERE dc.doc_hash IS NOT NULL")
    import sqlite3
    try:
        rows = out_conn.execute(sql).fetchall()
    except sqlite3.OperationalError:
        return _gate("G8", "单身份（双份检测）", "硬", "SKIP", [],
                     {"note": "doc_contents/questions 表缺失（检索库未建）"}, sql)
    bad = [r for r in rows if r["mirror_rows"]]
    mirror_total = sum(r["mirror_rows"] for r in bad)
    fails = [{"kind": "dual_identity", "md": r["md_rel"], "doc_hash": r["doc_hash"],
              "mirror_hash": r["mirror_hash"], "mirror_rows": r["mirror_rows"],
              "source_rows": r["source_rows"]} for r in bad[:20]]
    if len(bad) > 20:
        fails.append({"kind": "dual_identity_more", "bad_total": len(bad)})
    return _gate("G8", "单身份（双份检测）", "硬", "FAIL" if bad else "PASS", fails,
                 {"mapped_products": len(rows), "bad_products": len(bad),
                  "mirror_rows_total": mirror_total,
                  "note": "有源回链的产物若还挂 mirror 题行 = 同一原文抽了两遍"}, sql)


# ---------------- G10 答案可用性（P1-6，2026-12-15） ----------------
# 空答案率长期不在任何门禁里：生产库 19,689 题有 1,019 题（5.18%）答案为空，
# RAG 命中这类题只会把"资料不足"伪装成有资料。阈值按 qtype 分层——
# HR/项目/场景是开放式题型，语料里本来就没有标准答案，用全局单一阈值会被八股稀释，
# 分层才拦得住真正的回归。
#
# 阈值来源：2026-12-15 首版按当时（漏判口径）的实测值 + 约 40% 头部空间定；
# 同日修掉空白判据后实测基线抬到**全局 0.0692 / 八股 0.0306**（分母 19,722），
# 按同一条"实测 + 约 40%"规则重算：全局 0.0692×1.4≈0.097 → 0.09、
# 八股 0.0306×1.4≈0.043 → 0.045（取 0.005 的整数倍）。这不是放宽保护——
# 门禁现在看到的是**多 347 行**的真实空答案，比原来更严。
# 2026-12-18：阈值不动，只把**分母**改回发布池（见 `g10_answer_availability` 的口径说明）。
# 迁移 034 曾把 rejected/toc_noise 计入分母，叠加 `--reject` 清正文的语义后，
# 读数恒定 13.0%（docs/29 §554），`refresh` 被永久阻断——那已不是"更严"，而是不可满足。
ANSWER_EMPTY_MAX_GLOBAL = 0.09
ANSWER_EMPTY_MAX_BY_QTYPE = {"八股": 0.045, "场景": 0.15, "HR": 0.35, "算法": 0.10, "项目": 0.30}
ANSWER_EMPTY_DEFAULT_MAX = 0.20
ANSWER_QTYPE_MIN_N = 50

# 补答来源可见性（2026-12-15）：`answer_source` 让"人写的 / 模型补的 / 模型拒答过"在库内可查，
# 但看得见不等于守得住——LLM 补答一旦放量而没人复核，线上答案的可信度会静默滑坡
# （抽查已抓到形态完全正常的事实错误，qid 216189）。这里给一条**软**判据（WARN 不阻断）：
# `llm_unverified` 占"有答案行" > 0.20 → 未复核补答开始铺开，该安排人工复核了。
# 另有一条硬判据：`llm_unverified` 行必须有正文（状态自相矛盾 = 写库逻辑坏了）。
#
# 刻意**不**给"拒答率"设软阈值：`llm_refused` 行本身就没有答案，它的占比恒等于该批的空答案率，
# 早已被上面的空答案分层阈值覆盖；再设一条只会重复告警（首版加过，实测必然同时触发 4.5% 八股线）。
# 拒答数只进 detail 供可见。
ANSWER_UNVERIFIED_MAX_RATIO = 0.20

# 空白答案判据（2026-12-15 修正）：`TRIM(a_text)=''` 只去**空格**，SQLite 的 trim 默认集不含
# `\n`/`\t`/`\r`，于是 `a_text='\n\n'` 这种"只有换行的空壳"一律漏判——实测生产库漏掉
# 209 行（1,017 → 1,226），八股分层 0.012 → 0.0306，整整差 2.5 倍。判据与
# `extract` 侧写 `answer_state='missing'` 的口径（Python `strip()`）对齐，
# 单一定义在 `kb/db.py:ANSWER_BLANK_SQL`，门禁/统计/补答三处共用。
_ANSWER_BLANK = ANSWER_BLANK_SQL


def g10_answer_availability(out_conn, kb_conn=None) -> dict:
    """空答案率门禁：全局与各 qtype 分层都不得超阈值（样本 <50 的 qtype 只受全局约束）。

    口径（2026-12-18 v2.1 修正）：分母只取**发布池**——即可被检索到的题行。
    2026-12-16 复核 #7 曾要求"分母排除 rejected 会让驳回越多指标越好看"，故把
    rejected/toc_noise 计入分母；但同日落地的 `answer_backfill --reject` 是
    "清正文 + 置 rejected + record_status='excluded'"（`answer_backfill.reject`），
    而检索层本来就隐藏这两类行（`search._answer_filter`）。两条规则叠加的后果是：
    每驳回一条就机械抬高一次空答案率，且 `excluded` 行进不了发布池——迁移 034 后
    全局读数 13.0% > 9%，`refresh` 从此恒定 FAIL（docs/29 §0.0.36 已记"旧阈值会亮 FAIL"）。
    这不是回归而是口径错位：G10 量的是"用户能检索到的题里有答案的比例"，
    已被隐藏的行既不可能被检索到，也不该被算作可用性缺口；
    防"拿驳回落差粉饰指标"的守门改由 `answer_backfill.REJECT_MAX_RATIO`
    （单次驳回增量上限）+ `q_reject_log` 审计链承担，而不是让 G10 反向惩罚正常驳回。
    判据按可用列组合（检索库 `面经库.db` 没有 record_status，只有 answer_state）：
    `record_status='active'`（有该列时）＋ `answer_state NOT IN ('rejected','toc_noise')`；
    两列都没有的旧库按全量（不伪造读数）。

    传入 `kb_conn`（事实源 kb.sqlite，含双写两列）时，额外断言 034 不变式：
    `answer_state ∈ {rejected,toc_noise}` 却 `record_status='active'` 的历史脏行
    （会被 canonical/question_freq 当有效题）→ FAIL；反向遗留（已 excluded 但状态
    不再是噪声）只进 WARN 报数，不自动复活。旧库缺列时 `status_consistency.supported=false`。
    """
    cols = {r[1] for r in out_conn.execute("PRAGMA table_info(questions)")}
    pool: list[str] = []
    if "record_status" in cols:
        pool.append("COALESCE(record_status,'active')='active'")
    if "answer_state" in cols:
        pool.append("COALESCE(answer_state,'') NOT IN ('rejected','toc_noise')")
    w = (" WHERE " + " AND ".join(pool) if pool else "")
    hidden_w = (" WHERE NOT (" + " AND ".join(pool) + ")" if pool else "")
    sql = ("SELECT COALESCE(NULLIF(qtype,''),'(空)') AS qt, COUNT(*), "
           f"SUM(CASE WHEN {_ANSWER_BLANK} THEN 1 ELSE 0 END) "
           f"FROM questions{w} GROUP BY 1 ORDER BY 2 DESC")
    try:
        total, empty = out_conn.execute(
            "SELECT COUNT(*), "
            f"SUM(CASE WHEN {_ANSWER_BLANK} THEN 1 ELSE 0 END) "
            f"FROM questions{w}").fetchone()
    except Exception as ex:  # noqa: BLE001 —— 表/列缺失按 SKIP，不伪造 PASS
        return _gate("G10", "答案可用性", "硬", "SKIP", [],
                     {"why": f"questions 表不可用：{ex}"}, sql)
    if not total:
        return _gate("G10", "答案可用性", "硬", "SKIP", [], {"why": "questions 为空"}, sql)
    rate = (empty or 0) / total
    fails: list[dict] = []
    if rate > ANSWER_EMPTY_MAX_GLOBAL:
        fails.append({"scope": "全局", "questions": total, "empty": empty or 0,
                      "rate": round(rate, 4), "max": ANSWER_EMPTY_MAX_GLOBAL,
                      "suggest": "空答案补答（docs/49）或修正切题"})
    by_qtype: dict[str, dict] = {}
    for qt, n, e in out_conn.execute(
            "SELECT COALESCE(NULLIF(qtype,''),'(空)'), COUNT(*), "
            f"SUM(CASE WHEN {_ANSWER_BLANK} THEN 1 ELSE 0 END) "
            f"FROM questions{w} GROUP BY 1 ORDER BY 2 DESC"):
        r = (e or 0) / n
        cap = ANSWER_EMPTY_MAX_BY_QTYPE.get(qt, ANSWER_EMPTY_DEFAULT_MAX)
        judged = n >= ANSWER_QTYPE_MIN_N
        by_qtype[qt] = {"questions": n, "empty": e or 0, "rate": round(r, 4),
                        "max": cap, "judged": judged}
        if judged and r > cap:
            fails.append({"scope": f"qtype={qt}", "questions": n, "empty": e or 0,
                          "rate": round(r, 4), "max": cap,
                          "suggest": "该题型空答案补答或重切"})
    # 可见性：发布池之外的行（excluded/retired）只报数不判定。它们被检索隐藏，
    # 但读数要能从 detail 看出来，免得"分母变小"被误读成"数据变好"。
    excluded_detail: dict = {}
    if pool:
        try:
            en, ee = out_conn.execute(
                "SELECT COUNT(*), "
                f"SUM(CASE WHEN {_ANSWER_BLANK} THEN 1 ELSE 0 END) "
                f"FROM questions{hidden_w}").fetchone()
            excluded_detail = {"rows": en, "empty": ee or 0}
        except Exception as ex:  # noqa: BLE001 —— 缺列不伪造读数
            excluded_detail = {"why": f"发布池判据不可用：{ex}"}
    # 来源维度：按 answer_source 分列，并给两条软判据。旧库没有 answer_source 列时
    # 只记 note、不改判定（老库不该因为缺列被误判，`search._answer_sources` 同风格）。
    warns: list[dict] = []
    by_source: dict[str, int] = {}
    source_detail: dict = {}
    try:
        for src, n, e in out_conn.execute(
                "SELECT COALESCE(NULLIF(answer_source,''),'(源文档)'), COUNT(*), "
                f"SUM(CASE WHEN {_ANSWER_BLANK} THEN 1 ELSE 0 END) "
                f"FROM questions{w} GROUP BY 1 ORDER BY 2 DESC"):
            by_source[src] = n
            if src == "llm_unverified" and (e or 0):
                fails.append({"scope": "answer_source=llm_unverified", "questions": n,
                              "empty": e,
                              "note": "未复核补答行没有正文：写库逻辑矛盾"})
            source_detail[src] = {"questions": n, "empty": e or 0}
    except Exception as ex:  # noqa: BLE001 —— 缺列/旧库：来源口径未评，不伪造读数
        source_detail = {"why": f"answer_source 不可用：{ex}"}
    answered = (total or 0) - (empty or 0)
    unverified = by_source.get("llm_unverified", 0)
    refused = by_source.get("llm_refused", 0)
    if answered > 0 and unverified:
        ratio = unverified / answered
        source_detail["unverified_ratio"] = round(ratio, 4)
        if ratio > ANSWER_UNVERIFIED_MAX_RATIO:
            warns.append({"kind": "unverified_backfill_ratio", "ratio": round(ratio, 4),
                          "max": ANSWER_UNVERIFIED_MAX_RATIO, "n": unverified,
                          "suggest": "人工复核后 answer_backfill --accept <qid,...> 转 llm"})
    if answered + refused > 0 and refused:
        # 只记录：拒答行的占比恒等于该批空答案率，硬阈值已覆盖（见上面常量注释）
        source_detail["refused_ratio"] = round(refused / (answered + refused), 4)
    # 状态双写一致性（2026-12-20 复核）：canonical/question_freq 以 record_status 为准，
    # answer_state 已是 rejected/toc_noise 却仍 active 会让脏行进发布池/频次；硬断言阻断。
    status_detail: dict = {"supported": False}
    if kb_conn is not None:
        try:
            from mianjing_kb.answer_state import status_inconsistencies
            inc = status_inconsistencies(kb_conn)
            status_detail = {k: inc.get(k) for k in
                             ("supported", "should_be_excluded", "excluded_but_state_ok", "sample_qids")}
            if inc.get("supported") and inc.get("should_be_excluded"):
                fails.append({"scope": "record_status",
                              "count": inc["should_be_excluded"],
                              "sample_qids": inc.get("sample_qids", {}).get("should_be_excluded", []),
                              "note": "answer_state=rejected/toc_noise 却 record_status=active（034 双写不一致）",
                              "suggest": "先只读跑 scripts/reconcile_record_status.py，确认后 --apply 对账"})
            if inc.get("supported") and inc.get("excluded_but_state_ok"):
                warns.append({"kind": "record_status_excluded_but_state_ok",
                              "count": inc["excluded_but_state_ok"],
                              "sample_qids": inc.get("sample_qids", {}).get("excluded_but_state_ok", []),
                              "suggest": "已 excluded 但 answer_state 不再是 rejected/toc_noise；只报告，确认是否需人工复活"})
        except Exception as ex:  # noqa: BLE001 —— 旧库/缺表不阻断也不伪造 PASS
            status_detail = {"supported": False, "why": f"状态一致性检查不可用：{ex}"}
    if fails:
        state = "FAIL"
    elif warns:
        state = "WARN"
    else:
        state = "PASS"
    return _gate("G10", "答案可用性", "硬", state, fails,
                 {"population": " AND ".join(pool) if pool else "all",
                  "excluded": excluded_detail,
                  "global_rate": round(rate, 4), "global_max": ANSWER_EMPTY_MAX_GLOBAL,
                  "by_qtype": by_qtype, "min_n_per_qtype": ANSWER_QTYPE_MIN_N,
                  "by_source": by_source, "source_detail": source_detail,
                  "status_consistency": status_detail,
                  "warnings": warns,
                  "note": "空答案率按 qtype 分层判定：HR/项目/场景这类开放式题型天然没有标准答案，"
                          "全局单一阈值会被八股稀释，分层才拦得住回归；分母只含发布池"
                          "（record_status=active / answer_state 非 rejected·toc_noise），"
                          "被检索隐藏的行只在 excluded 报数、不参与判定"}, sql)


# ---------------- G7 文档一致性（软） ----------------
def g7_docs(repo_root: Path, actual_tests: int) -> dict:
    """文档一致性（软）：以 `doc_audit.check_repo()` 为单一来源 + README 锚点判据。

    2026-12-10 评审 M26：旧实现只找 README 里的三个锚点（`tests/…N 个用例` /
    `## 尚未实现` / `docs/…~ N`），现行 README 一个都没有 → G7 实际恒 PASS；而且它与
    `doc_audit.py`（状态枚举、docs/19、docs/03、README 引用、docs 状态头）构成两套并行实现，
    后者长期零调用。现在 G7 委托 doc_audit（CI 也直接跑 `python -m mianjing_kb.doc_audit`），
    README 锚点判据保留——锚点存在时才生效，不存在不再让门禁"看起来在跑"。
    """
    warns = []
    readme_p = repo_root / "README.md"
    readme = readme_p.read_text(encoding="utf-8") if readme_p.exists() else ""
    m = re.search(r"tests/[^\n]*?(\d+)\s*个用例", readme)
    if m and int(m.group(1)) != actual_tests:
        warns.append({"kind": "tests_count_stale",
                      "readme": int(m.group(1)), "actual": actual_tests})
    # README 里的 `docs/...md` 必须真实存在：归档/改名后最容易留下死链（2026-11-19 R3 归档）
    for ref in sorted(set(re.findall(r"`?(docs/[\w./\-]+\.md)`?", readme))):
        if not (repo_root / ref).exists():
            warns.append({"kind": "readme_doc_missing", "path": ref})
    # 「尚未实现」节的列表项不得列 mianjing_kb/ 已存在的脚本（`- ~~` 删除线=已落地条目，跳过；
    # 正文括号里的脚本引用不在行首列表项上，不构成"声称未实现"）
    sec = re.search(r"## 尚未实现.*?(?=\n## |\Z)", readme, re.S)
    if sec:
        for line in sec.group(0).splitlines():
            s = line.strip()
            if not s.startswith("-") or s.startswith("- ~~"):
                continue
            m = re.search(r"`([\w/]+\.py)`", s)
            if m and (repo_root / "mianjing_kb" / m.group(1)).exists():
                warns.append({"kind": "unimplemented_listed_but_exists", "script": m.group(1)})
    # docs 编号范围：README 目录树 docs 行的 "~ N" 上界 vs docs/ 实际最大编号
    m = re.search(r"docs/[^\n]*?~\s*(\d+)", readme)
    if m:
        nums = [int(m2.group(1)) for p in (repo_root / "docs").glob("*.md")
                if (m2 := re.match(r"(\d+)-", p.name))]
        if nums and int(m.group(1)) < max(nums):
            warns.append({"kind": "docs_index_stale",
                          "readme_upto": int(m.group(1)), "actual_max": max(nums)})
    # M26：单一来源——doc_audit 的问题原样带进 G7（kind 加 doc_audit: 前缀便于区分来源）
    from mianjing_kb import doc_audit
    audit = doc_audit.check_repo(repo_root)
    for it in audit["issues"]:
        warns.append({"kind": f"doc_audit:{it.get('kind', 'unknown')}",
                      **{k: v for k, v in it.items() if k != "kind"}})
    state = "PASS" if not warns else "WARN"
    return _gate("G7", "文档一致性", "软", state, warns,
                 {"actual_tests": actual_tests,
                  "doc_audit_issues": len(audit["issues"]),
                  "doc_audit_docs": audit["counts"].get("docs")}, "")


def _collect_tests(repo_root: Path) -> int:
    """pytest --collect-only 实际用例数（G7 用；失败返回 -1 不阻断）。"""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "tests", "--collect-only", "-q"],
            capture_output=True, text=True, cwd=str(repo_root), timeout=120,
            # 2026-12-10 评审 C7 同类：不给 encoding 时按本机 locale 解码，非 ASCII 输出
            # 会抛 UnicodeDecodeError 并被下面的 except 吞成 -1（G7 静默失去用例数判据）。
            encoding="utf-8", errors="replace")
        m = re.search(r"(\d+)\s+tests?\s+collected", proc.stdout)
        return int(m.group(1)) if m else -1
    except Exception:  # noqa: BLE001
        return -1


def _ro_uri(path: Path | str) -> str:
    """只读 SQLite URI：用 as_uri() 做百分号编码，避免路径里的空格/#/? 破坏 URI。"""
    return Path(path).resolve().as_uri() + "?mode=ro"


def _db_identity(path: Path | str) -> dict:
    """库指纹：主文件 + WAL/SHM 侧车（候选 #58）。

    WAL-only 提交不改主文件 size/mtime；只绑主文件会把"库已变"误判成"报告仍新鲜"。
    """
    p = Path(path)
    try:
        st = p.stat()
        out = {"path": str(p), "size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns}
    except OSError:
        return {"path": str(p), "missing": True}
    sidecars = {}
    for suffix in ("-wal",):
        # 只绑 -wal 的非零 size：读连接收尾会 TRUNCATE/删除 WAL（0 字节残件与无侧车
        # 语义等价）；已提交未 checkpoint 的变更必然使 size>0，足以判过期。
        sp = Path(str(p) + suffix)
        try:
            size = sp.stat().st_size
        except OSError:
            continue
        if size > 0:
            sidecars[suffix] = {"size_bytes": size}
    if sidecars:
        out["sidecars"] = sidecars
    return out


def write_report(build_dir: Path, gates: list[dict], elapsed: float,
                 identity: dict | None = None) -> tuple[Path, Path]:
    """verify_report.json / .md 落盘。identity 绑定数据库版本，供消费方拒绝过期报告。"""
    hard_fail = blocking_gates(gates)
    hard_skip = [g["id"] for g in gates if g.get("state") == "SKIP"]
    summary = {
        "at": datetime.now().strftime(NOW_FMT),
        "elapsed_sec": round(elapsed, 1),
        "hard_fail": len(hard_fail),
        "blocking": [g["id"] for g in hard_fail],
        "hard_skip": hard_skip,
        "verdict": "FAIL" if hard_fail else "PASS",
        "gates": {g["id"]: g["state"] for g in gates},
        "db_identity": identity or {},
    }
    js = build_dir / "verify_report.json"
    # 评审 T73：报告必须原子写——写到一半被杀/磁盘满会留下截断 JSON，status 与消费方读到直接
    # JSONDecodeError，门禁结论变成"读不出来"而不是"上次是什么"。仓库已有 kb/atomic.py。
    atomic.atomic_write_text(js, json.dumps({"summary": summary, "gates_detail": gates},
                                            ensure_ascii=False, indent=1), encoding="utf-8")

    lines = [f"# 核账门禁报告（{summary['at']}）", "",
             f"- 结论：**{summary['verdict']}**（强制硬门 FAIL/SKIP {len(hard_fail)} 道，耗时 {summary['elapsed_sec']}s）",
             f"- 强制门禁：{'、'.join(ENFORCED_GATES)}（SKIP 按失败处理，与 refresh.check_gates 同口径）",
             f"- 未跑成的门（SKIP）：{'、'.join(hard_skip) if hard_skip else '无'}",
             f"- 数据库指纹：`{json.dumps(summary['db_identity'], ensure_ascii=False)}`",
             "- 口径：G1-G5、G8-G10 刷新后必跑（G9 Golden Query 为硬门）；G6/G6b 打标后；G7 pre-commit（--docs）", ""]
    for g in gates:
        n = len(g["fails"])
        lines.append(f"## {g['id']} {g['name']} — {g['state']}（{g['level']}，问题 {n} 项）")
        if g["sql"]:
            lines.append(f"- SQL/口径：`{g['sql'][:200]}`")
        if g["detail"]:
            lines.append(f"- 明细：{json.dumps(g['detail'], ensure_ascii=False)}")
        for f in g["fails"][:10]:
            lines.append(f"  - {json.dumps(f, ensure_ascii=False)}")
        if n > 10:
            lines.append(f"  - …共 {n} 项，全量见 verify_report.json")
        lines.append("")
    md = build_dir / "verify_report.md"
    atomic.atomic_write_text(md, "\n".join(lines), encoding="utf-8")
    return js, md


def write_backfill_plan(build_dir: Path, gates: list[dict]) -> Path:
    """G1/G2 FAIL 项 → build/backfill_plan.csv（门禁即清单，docs/15 §2.1-3）。

    只收文件级补录项；G3-G8 的结论不是"某文件该补什么"，混进来会让清单行数虚高。
    """
    plan = []
    for g in gates:
        if g["id"] not in ("G1", "G2"):
            continue
        for f in g["fails"]:
            plan.append({"gate": g["id"], **f})
    out = build_dir / "backfill_plan.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["gate", "rel", "file_name", "ext", "category",
                                           "has_doc_contents", "has_questions", "kind", "suggest"])
        w.writeheader()
        for row in plan:
            w.writerow({k: row.get(k, "") for k in w.fieldnames})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G1-G8/G6b 核账门禁（任一硬门禁 FAIL 即非 0 退出）")
    ap.add_argument("--docs", action="store_true", help="加跑 G7 文档一致性（pre-commit 用）")
    ap.add_argument("--audit-converted", action="store_true",
                    help="只盘点 superseded 行的 converted_to 能否解析到有效后继（T19）")
    ap.add_argument("--kb-db", default=str(config.DB_PATH), help="台账 kb.sqlite")
    ap.add_argument("--out-db", default=str(Path(config.BUILD_DIR) / "面经库.db"),
                    help="检索库 面经库.db")
    args = ap.parse_args(argv)

    import sqlite3
    started = time.perf_counter()
    kb_conn = sqlite3.connect(_ro_uri(args.kb_db), uri=True)
    kb_conn.row_factory = sqlite3.Row
    if args.audit_converted:
        rows = audit_converted(kb_conn)
        unresolved = [r for r in rows if not r["resolved"]]
        # 只把"有目标却解析不到"算问题：99 区里 superseded 且从未写过 converted_to 的行
        # 本来就没有后继（被覆盖/被删/纯重复），它们进 no_target_rows 供人工抽查，不算失败。
        bad = [r for r in unresolved if r["targets"]]
        print(json.dumps({
            "superseded_rows": len(rows),
            "resolved": len(rows) - len(unresolved),
            "unresolved": len(unresolved),
            "unresolved_with_target": len(bad),
            "legacy_rows": sum(1 for r in rows if r["legacy"]),
            "no_target_rows": sum(1 for r in rows if r["no_target"]),
            "unresolved_detail": bad[:50],
        }, ensure_ascii=False, indent=1))
        kb_conn.close()
        return 1 if bad else 0
    out_conn = sqlite3.connect(_ro_uri(args.out_db), uri=True)
    out_conn.row_factory = sqlite3.Row
    try:
        try:  # vec_questions 是 vec0 虚表，校验它需要 sqlite_vec 扩展（可用则加载，G4 自行降级 WARN）
            import sqlite_vec
            out_conn.enable_load_extension(True)
            sqlite_vec.load(out_conn)
            out_conn.enable_load_extension(False)
        except ImportError:
            pass
        skip_entries = load_skip_entries()
        skip = {rel: x["reason"] for rel, x in skip_entries.items()}
        build_dir = Path(config.BUILD_DIR)

        gates = [
            g1_coverage(kb_conn, out_conn, skip, skip_entries),
            g2_chain(out_conn, Path(config.QUESTION_MD_DIR), build_dir / "ocr_text", skip),
            g3_topic(out_conn),
            g4_index(out_conn),
            g5_disk(kb_conn, Path(config.CORPUS_ROOT), build_dir),
            g6_label(kb_conn),
            g6b_golden(kb_conn),
            g8_single_identity(out_conn),
            g10_answer_availability(out_conn, kb_conn=kb_conn),
        ]
        if args.docs:
            repo_root = Path(__file__).resolve().parents[1]
            gates.insert(-1, g7_docs(repo_root, _collect_tests(repo_root)))
    finally:
        # 评审 T63：门禁函数抛异常时连接随 traceback 帧存活（Windows 下还会占住库文件句柄）。
        kb_conn.close()
        out_conn.close()

    identity = {"kb": _db_identity(args.kb_db), "out": _db_identity(args.out_db)}
    js, md = write_report(build_dir, gates, time.perf_counter() - started, identity)
    plan = write_backfill_plan(build_dir, gates)
    hard_fail = blocking_gates(gates)
    print(json.dumps({
        "verdict": "FAIL" if hard_fail else "PASS",
        "gates": {g["id"]: g["state"] for g in gates},
        "hard_fail": [g["id"] for g in hard_fail],
        "hard_skip": [g["id"] for g in gates if g["state"] == "SKIP"],
        "fails_total": sum(len(g["fails"]) for g in gates),
        "backfill_plan_rows": sum(len(g["fails"]) for g in gates if g["id"] in ("G1", "G2")),
        "out_json": str(js), "out_md": str(md), "out_plan": str(plan),
    }, ensure_ascii=False, indent=1))
    return 1 if hard_fail else 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())

