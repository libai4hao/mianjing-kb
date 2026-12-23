# -*- coding: utf-8 -*-
"""P2-④ build_db：kb.sqlite（source_documents + questions）→ 面经库.db（检索库）。

- documents：classified 源文档（含 source_count/sources_json 书签源边界）
- questions：13.5k 题块（q/a/qtype/conf/topic + q_norm_hash 供一题多源聚合）
- doc_contents：只作 `md_rel` 回链与身份台账（2026-12-23 性能评审 P2-1 起 `content`
  写空串，正文在 `20-题库MD` 磁盘上；旧版曾存 200000 字正文，无人读）。
  仍不建 docs_fts（见 M12）。
- questions_fts：题干 + 答案[:8000]（trigram）；2026-12-23 起改为 external content
  （`content='questions', content_rowid='qid'`），索引只存倒排、正文不再存第二遍；
  建库末尾跑一次 FTS5 `integrity-check` 校验索引与 questions 一致。
- vec_questions：向量表由 embed_questions 建（sqlite-vec）；本脚本重建时**连带 DROP**，
  否则旧向量会按 qid 残留在新题表上（新题无向量、已删题留旧向量，检索静默少召回）。
  直跑本脚本后需要 `python -m mianjing_kb.embed_questions --reembed`（或直接走 refresh.py）。

用法：
    python -m mianjing_kb.build_db               # 全量重建（面经库.db，DROP+CREATE）
    python -m mianjing_kb.build_db --query 端口   # 建完顺手验证一条 2 字查询
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb.kb import config, db, mdmap, status, wlock  # noqa: E402
from mianjing_kb.kb.textnorm import normalize_search_text  # noqa: E402

OUT_DB = Path(config.BUILD_DIR) / "面经库.db"
MD_ROOT = Path(config.CORPUS_ROOT) / "20-题库MD"

# R6-16：DROP+CREATE 与灌数必须同事务——原来走 executescript，它隐式 COMMIT，
# DDL 先落地；之后灌数任何失败都回滚不了，--direct 直写线上库会留下空表。
_REBUILD_DDL = """
DROP TABLE IF EXISTS documents; DROP TABLE IF EXISTS questions;
DROP TABLE IF EXISTS question_tags;
DROP TABLE IF EXISTS doc_contents;
DROP TABLE IF EXISTS questions_fts; DROP TABLE IF EXISTS docs_fts;
-- 向量表不在本脚本建，但不能留旧表：rowid=qid 与重建后的 questions 会错位（2026-11-19 审核修复）
DROP TABLE IF EXISTS vec_questions;
CREATE TABLE documents(
  doc_hash TEXT PRIMARY KEY, file_name TEXT, category TEXT, topic TEXT, sub_topic TEXT,
  collection TEXT, source_trust TEXT, dir_path TEXT,
  source_count INTEGER, sources_json TEXT, note TEXT);
CREATE TABLE questions(
  qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER,
  q_text TEXT, a_text TEXT, qtype TEXT, conf TEXT,
  q_norm_hash TEXT, topic TEXT, category TEXT,
  difficulty INTEGER, tags_json TEXT, position TEXT, quality TEXT, q_key TEXT,
  answer_source TEXT,
  answer_state TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_qdoc ON questions(doc_hash);
CREATE INDEX IF NOT EXISTS idx_qnorm ON questions(q_norm_hash);
CREATE UNIQUE INDEX IF NOT EXISTS uq_qkey ON questions(q_key);
CREATE TABLE question_tags(
  qid INTEGER NOT NULL, tag TEXT NOT NULL, tag_norm TEXT NOT NULL,
  PRIMARY KEY(qid, tag_norm));
CREATE INDEX IF NOT EXISTS idx_qt_tag ON question_tags(tag_norm, qid);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT,
  mirror_hash TEXT, content TEXT);
CREATE INDEX IF NOT EXISTS idx_dc_mirror ON doc_contents(mirror_hash);
CREATE INDEX IF NOT EXISTS idx_dc_doc ON doc_contents(doc_hash);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram',
  content='questions', content_rowid='qid');
"""


def _base_stem(stem: str) -> str:
    """剥同名冲突后缀：`面试题_a1b2c3d4`（reconvert 单下划线）与
    `面试题__a1b2c3d4`（backfill 双下划线）两种口径都要剥干净。
    双下划线必须先判且判两位——否则会被单下划线分支剥成 `面试题_` 留尾（2026-11-17 审核修复）。"""
    if len(stem) > 10 and stem[-10] == "_" and stem[-9] == "_" and \
            all(c in "0123456789abcdef" for c in stem[-8:]):
        return stem[:-10]
    if len(stem) > 9 and stem[-9] == "_" and \
            all(c in "0123456789abcdef" for c in stem[-8:]):
        return stem[:-9]
    return stem


def _tags_list(raw) -> list[str]:
    """tags 列（JSON 数组）→ 去空白后的字符串列表；坏值按空数组处理。"""
    try:
        vals = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(vals, list):
        return []
    return [str(x).strip() for x in vals if str(x).strip()]


def _tags_json(raw) -> str:
    """检索库只存合法 JSON 数组，避免把 kb 里的坏值原样带过去。"""
    return json.dumps(_tags_list(raw), ensure_ascii=False)


def build(out_db: Path | None = None) -> dict:
    # 路径在调用时取 config（T3 改名后模块常量和默认参数会跨测试/跨进程冻结成旧值）
    out_db = Path(out_db or (Path(config.BUILD_DIR) / "面经库.db"))
    md_root = Path(config.CORPUS_ROOT) / "20-题库MD"
    src = db.connect(config.DB_PATH, create=False, readonly=True)
    started = time.perf_counter()
    out = sqlite3.connect(str(out_db))
    vec_before = 0
    try:                                    # 旧向量行数：DROP 前先记，结尾提示才具体
        vec_before = out.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0]
    except sqlite3.OperationalError:
        pass
    out.execute("PRAGMA journal_mode=WAL")   # 必须在显式事务之外
    # R6-16：以下 DDL+灌数同处一个显式事务；任何异常整体回滚，线上库保持上一次成品。
    try:
        out.execute("BEGIN")
        for _stmt in db.split_sql(_REBUILD_DDL):
            out.execute(_stmt)
        # ---- documents：内容池源文档（classified/processing/processed） ----
        docs = src.execute(
            "SELECT doc_hash, file_name, category, topic, sub_topic, collection, source_trust, "
            "       dir_path, source_count, sources_json, note FROM source_documents "
            f"WHERE status IN {status.sql_in(status.INGESTED)}").fetchall()
        out.executemany(
            "INSERT INTO documents(doc_hash, file_name, category, topic, sub_topic, collection, "
            "  source_trust, dir_path, source_count, sources_json, note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [tuple(r) for r in docs])
        # ---- doc_contents：md 产物回链/身份台账（content 写空串，正文不落库）——先于 questions 落库 ----
        # 身份口径统一走 `kb/mdmap.py`（P0-1）：md 是"产物"，doc_hash 取源身份；
        # 同一源多份产物时只把主产物当 identity，但**所有** md 都要进 doc_contents（G2 要求磁盘 md 全覆盖）。
        # source_documents 题目会在下方按 INGESTED 状态过滤；doc_pool 用于校验无
        # source_documents 记录的 md-mirror 身份，以及旧版主映射 MD 的可追溯镜像题。
        # 这样排除表/退役源防复活规则仍与抽题池一致，不能把所有 LEFT JOIN 未命中的
        # questions 都当成合法孤儿，否则历史失效题会重新发布。
        from mianjing_kb.extract import (_orphan_owned_by_retired_source, _source_rels,
                                         doc_pool)
        eligible_pool, mapping = doc_pool(src, md_root=md_root)
        source_rels = _source_rels(src)
        eligible_pool_keys = {doc_hash for doc_hash, _path in eligible_pool}
        eligible_source_hashes = eligible_pool_keys - set(mapping.orphans)
        # 旧版单身份收敛前可能留有以 md-mirror hash 记账的题：当前有效的映射 MD
        # 仍可追溯这些历史题；有效孤儿则继续使用自己的 md-mirror 身份。
        eligible_mirrors = (eligible_pool_keys & set(mapping.orphans)) | {
            mdmap.mirror_hash(rel) for doc_hash, (rel, _path) in mapping.by_doc.items()
            if doc_hash in eligible_source_hashes
        }
        mirror_topic: dict[str, str] = {}
        mirror_cat: dict[str, str] = {}
        n_docs_content = 0
        n_retired_skipped = 0
        for prod in mapping.products:
            rel = prod["rel"]
            if not prod["doc_hash"] and _orphan_owned_by_retired_source(rel, source_rels):
                # 2026-12-10：退役源产物的孤儿 md 不进 doc_contents——extract 按同一规则
                # 不抽它们（否则隔离/废弃件会以 md-mirror 复活），但 build_db 仍写入会让
                # G2 判 md_zero_questions 且永远无法通过（既无题、也不允许补抽）。
                # 排除后 G2 改判 md_not_in_db，需在 skip_log 登记 converted_only 豁免。
                n_retired_skipped += 1
                continue
            mirror_hash = mdmap.mirror_hash(rel)
            parts = rel.split("/")
            # F10（2026-11-19）：<category>/<topic>/<stem>.md 三段才有 topic 段；两段路径
            # parts[-2]==parts[0]==category，原 len>=2 会把 category 误当 topic。
            t_guess = parts[-2] if len(parts) >= 3 else ""
            c_guess = parts[0] if len(parts) >= 2 else ""
            mirror_topic[mirror_hash] = t_guess
            mirror_cat[mirror_hash] = c_guess
            doc_hash = prod["doc_hash"]
            if doc_hash:                                 # 源件 topic 空时同样走目录推断兜底
                mirror_topic.setdefault(doc_hash, t_guess)
                mirror_cat.setdefault(doc_hash, c_guess)
            out.execute(
                "INSERT INTO doc_contents(md_rel, doc_hash, mirror_hash, content) VALUES(?,?,?,?)",
                (rel, doc_hash, mirror_hash, ""))
            n_docs_content += 1
        # ---- questions ----
        # 题级 topic 优先（006 列，batch_label merge 的事实源落点）→ 文档级 → 镜像继承兜底
        # T22：difficulty/tags/position/quality 只存在于 kb.sqlite，必须下沉到检索库才能过滤。
        # M12：原来 fetchall 把全量题一次拉进内存；改为游标分块（2000 行）——同一条连接
        # 上边读边写目标库，内存占用与题量脱钩，插入语句与字段口径不变。
        src_qcols = {r[1] for r in src.execute("PRAGMA table_info(questions)")}
        q_where = (" WHERE COALESCE(q.record_status,'active')<>'retired'"
                   if "record_status" in src_qcols else "")
        q_sql = (
            "SELECT q.qid, q.doc_hash, q.seq, q.q_text, q.a_text, q.qtype, q.conf, q.q_norm_hash, "
            "       COALESCE(q.topic, sd.topic, ''), COALESCE(sd.category, ''), "
            "       q.difficulty, q.tags, q.position, q.quality, q.q_key, sd.status AS source_status, "
            # 答案出处随库发布（2026-12-15）：`answer_source='llm'` 是本地模型补答的，
            # 与源文档答案必须能区分——补答库事实性不做保证（实测有过编造上市日期），
            # 生产库若丢掉这一列，下游就没法对机器答案降权或加标注。
            "       COALESCE(q.answer_source,''), COALESCE(q.answer_state,'') "
            "FROM questions q LEFT JOIN source_documents sd ON sd.doc_hash=q.doc_hash"
            + q_where)

        def _flush_q(rows: list) -> None:
            # 2026-12-15：题面/答案写库前做部首归一（康熙部首 → 规范汉字）。索引侧与查询侧
            # 必须同口径——生产库 11.21% 的题含这类码位，不归一则 FTS 与向量通道都检索不到。
            q_text = [normalize_search_text(r[3]) for r in rows]
            a_text = [(normalize_search_text(r[4]) or "")[:8000] for r in rows]
            out.executemany(
                "INSERT INTO questions(qid, doc_hash, seq, q_text, a_text, qtype, conf, "
                "  q_norm_hash, topic, category, difficulty, tags_json, position, quality, q_key, "
                "  answer_source, answer_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(r[0], r[1], r[2], q_text[i], a_text[i], r[5], r[6], r[7],
                  r[8] or mirror_topic.get(r[1], ""), r[9] or mirror_cat.get(r[1], ""),
                  r[10], _tags_json(r[11]), r[12], r[13],
                  r[14] or f"{r[1]}:{r[7]}", r[16], r[17]) for i, r in enumerate(rows)])
            out.executemany(
                "INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(?,?,?)",
                [(r[0], q_text[i], a_text[i]) for i, r in enumerate(rows)])
            # T22：标签规范化索引。json 数组里的每个值落一行；同一题同标签去重，供 --tag 过滤。
            tag_rows = []
            for r in rows:
                for tag in _tags_list(r[11]):
                    norm = tag.strip().lower()
                    if norm:
                        tag_rows.append((r[0], tag.strip(), norm))
            out.executemany(
                "INSERT OR IGNORE INTO question_tags(qid, tag, tag_norm) VALUES(?,?,?)", tag_rows)

        buf: list = []
        for r in src.execute(q_sql):
            if (r["source_status"] in status.INGESTED
                    or (r["source_status"] is None and r["doc_hash"] in eligible_mirrors)):
                buf.append(r)
                if len(buf) >= 2000:
                    _flush_q(buf)
                    buf = []
        if buf:
            _flush_q(buf)
        # 2026-12-23（性能评审 P2-1）：questions_fts 为 external content，索引一致性不再能靠
        # `SELECT rowid FROM questions_fts` 验证（那会直接读 questions）——建库时让 FTS5 自检
        # 索引与 questions 是否一致，不一致直接抛错、整体回滚，影子库进不了门禁。
        out.execute("INSERT INTO questions_fts(questions_fts) VALUES('integrity-check')")
        out.commit()
        n_doc = out.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        n_q = out.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
        n_tags = out.execute("SELECT COUNT(*) FROM question_tags").fetchone()[0]
    except BaseException:
        out.rollback()
        raise
    finally:
        # 评审 T63：异常路径也要关连接——否则影子库句柄被占，Windows 下 refresh 的
        # _cleanup(shadow) 删不掉影子库，输出 leftover_locked 误导排查。
        out.close()                 # 先关再量体积：WAL 未 checkpoint 时主文件会偏小
        src.close()
    elapsed = round(time.perf_counter() - started, 1)
    size_mb = round(out_db.stat().st_size / 1e6, 1)
    return {"documents": n_doc, "questions": n_q, "doc_contents": n_docs_content,
            "doc_contents_skipped_retired": n_retired_skipped,
            "question_tags": n_tags,
            "size_mb": size_mb, "elapsed_sec": elapsed, "db": str(out_db),
            "vec_dropped": True, "vec_rows_before": vec_before}


def demo_query(out_db: Path, keyword: str, limit: int = 5) -> list[dict]:
    con = sqlite3.connect(str(out_db))
    con.row_factory = sqlite3.Row
    if len(keyword) < 3:
        # FTS5 trigram 硬限制：查询串必须 ≥3 字符；2 字查询走 LIKE 兜底（13.5k 行全扫 ~ms 级）
        rows = con.execute(
            "SELECT q.qid, q.q_text, q.qtype, q.topic, d.file_name "
            "FROM questions q LEFT JOIN documents d ON d.doc_hash=q.doc_hash "
            "WHERE q.q_text LIKE ? OR q.a_text LIKE ? LIMIT ?",
            (f"%{keyword}%", f"%{keyword}%", limit)).fetchall()
    else:
        # R6-43：与 search 同款引号短语口径——裸 MATCH 遇到 `"`/`:` 等语法字符直接炸
        fts = '"' + keyword.replace('"', '""') + '"'
        rows = con.execute(
            "SELECT q.qid, q.q_text, q.qtype, q.topic, d.file_name "
            "FROM questions_fts f JOIN questions q ON q.qid=f.rowid "
            "LEFT JOIN documents d ON d.doc_hash=q.doc_hash "
            "WHERE questions_fts MATCH ? ORDER BY rank LIMIT ?", (fts, limit)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="建检索库 面经库.db")
    ap.add_argument("--query", default=None, help="建完后验证一条 FTS 查询")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--direct", action="store_true",
                    help="允许绕过 refresh 直写线上库（仅排障/演示用；正常走 kb refresh）")
    args = ap.parse_args(argv)
    if not args.direct:
        print(json.dumps({
            "verdict": "ABORT",
            "why": "build_db 会 DROP 向量表并重写线上 面经库.db，已禁止直跑",
            "note": ("请用 kb refresh（内部建影子库 + G1–G5/G8/G10 + 原子切换 + reembed）；"
                     "确需排障请加 --direct，并在之后跑 embed 补向量"),
        }, ensure_ascii=False, indent=1))
        return 2
    online = Path(config.BUILD_DIR) / "面经库.db"
    try:
        with wlock.write_lock("online", tool="build_db", build_dir=online.parent,
                              target=online):
            stats = build()
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex),
                          "note": "另有工具在写线上库（refresh/embed/build_db）；稍后重试"},
                         ensure_ascii=False, indent=1))
        return 2
    print(json.dumps(stats, ensure_ascii=False, indent=1))
    print(f"[build_db] 向量表已清空（DROP 前 {stats['vec_rows_before']} 行）；"
          "如需向量检索请跑 embed（refresh 会自动 reembed），否则 search 降级 kw", file=sys.stderr)
    if args.query:
        # R6-44：用调用时算好的 online，不吃导入期冻结的 OUT_DB（config 变更会查错库）
        hits = demo_query(online, args.query, args.limit)
        print(json.dumps({"query": args.query, "hits": len(hits), "rows": hits},
                         ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
