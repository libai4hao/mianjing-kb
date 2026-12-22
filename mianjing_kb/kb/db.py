# -*- coding: utf-8 -*-
"""SQLite 连接与迁移。

**版本清单的唯一事实源是本文件的 `MIGRATIONS`**（评审 M11）：`meta/schema/*.sql` 只是其中
一部分版本的 SQL 载荷（`001/003/004/005/007/008`），其余版本（含 006 题级 topic、009 之后
全部）都在代码里用 `_ensure_*` 实现，没有独立 .sql 文件。任何"001~0NN"的范围说法都会漂，
要报版本范围请现算 `MIGRATIONS[-1][0]`，别在文档里手抄。

迁移口径（2026-11-19 统一，替换原先"SQL 文件 + db.py 里一串 _ensure_*"两套逻辑）：
- 唯一入口是 `MIGRATIONS` 有序注册表，每一项是 (版本号, 幂等函数)；
- 已应用的版本记在 `schema_version(version, applied_at)`；
- 没有 .sql 的版本也照记版本号，不再出现"006 找不到迁移文件"的歧义。

事务与并发（T14，2026-11-19 二审）：
- 每个迁移单独一个 `BEGIN IMMEDIATE` 事务，迁移体 + 版本记账同生共死：中途失败回滚到
  "这个版本没发生过"，下次连接从该版本续跑，不会留下半张表/半列；
- 版本表在**锁内二次校验**：两个进程同时 migrate 时，后拿到写锁的进程会看到版本已落地，
  直接放行而不是重放 DDL；拿锁失败按 busy_timeout 排队，超时才报错；
- `executescript` 会隐式 COMMIT（把外面的事务顶掉），所以 SQL 文件一律用
  `split_sql()` 拆成单句 `execute`；脚本里的 `PRAGMA` 在事务内无效（journal_mode 还会
  直接报错），由 `exec_script(skip_pragma=True)` 跳过——连接层已经设过。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import config, events, status

SCHEMA_FILE = Path(config.META_DIR) / "schema" / "001_init.sql"
NOW_FMT = "%Y-%m-%dT%H:%M:%S"
BACKUP_KEEP = 5
# 崩溃残留临时文件的回收龄期：只清超过该期限的 .tmp 文件，避免并发备份互删正在写的临时文件。
STALE_TMP_AGE_SEC = 600


def _is_stale_tmp(p: Path, *, min_age: float = STALE_TMP_AGE_SEC,
                  now: float | None = None) -> bool:
    try:
        if not p.is_file():
            return False
        age = (time.time() if now is None else now) - p.stat().st_mtime
    except OSError:
        return False
    return age >= min_age


def _cleanup_stale_tmp_files(directory: Path, pattern: str, *,
                             skip: set[Path] | None = None,
                             min_age: float = STALE_TMP_AGE_SEC) -> int:
    """回收匹配 pattern 且 mtime 超过 min_age 的临时文件，返回删除个数。

    旧实现无条件删除同 stem 的全部 `.db.tmp-*`：若另一个进程正并发备份/镜像复制，
    会删掉其尚在写入的临时文件，导致对方后续 `os.replace` 失败。按龄期过滤后，
    正常进行中的临时文件保留，只有崩溃残留（或长时间卡死的旧临时文件）被回收。
    """
    removed = 0
    skip = skip or set()
    for p in directory.glob(pattern):
        if p in skip or not _is_stale_tmp(p, min_age=min_age):
            continue
        try:
            p.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return removed
BACKUP_DAILY_KEEP = 14
BACKUP_WEEKLY_KEEP = 8
BEGIN_RETRIES = 5
COUNT_FIELDS = {"status", "category", "collection", "source_trust", "topic",
                "sub_topic", "ext", "parent_dir", "batch_id", "gate_result"}

# batches.state（T11）：intake 分块提交时先写 running，正常结束写 completed，异常写 failed
BATCH_RUNNING = "running"
BATCH_COMPLETED = "completed"
BATCH_FAILED = "failed"
BATCH_STATES = (BATCH_RUNNING, BATCH_COMPLETED, BATCH_FAILED)
_BATCH_COUNT_FIELDS = ("added", "duplicated", "moved", "quarantined", "ignored")

# 「答案为空」的唯一 SQL 判据（2026-12-15）。SQLite 的 `TRIM(x)` 默认只去**空格**，
# 不含 `\n` / `\t` / `\r`，于是 `a_text='\n\n'` 这种"只有换行的空壳"在
# `TRIM(a_text)=''` 下全都算"有答案"——生产库实测漏 347 行（1,017 → 1,364），
# 八股分层空答案率 0.012 → 0.0306，差 2.5 倍。
# 这里显式给出空白字符集，与 `extract` 侧按 Python `strip()` 写 `answer_state` 的口径对齐
# （实测两者在生产库上口径完全一致，无残余差异）：
# G10 门禁、`answer_state` 统计、`answer_backfill` 的补答目标必须用同一个判据，
# 否则同一件事会有两个答案（门禁看不见的行，补答也永远选不到）。
ANSWER_BLANK_SQL = "(a_text IS NULL OR TRIM(a_text, char(9) || char(10) || char(13) || ' ') = '')"


def ro_uri(path: Path | str) -> str:
    """只读 SQLite URI：路径必须 percent-encode 后再拼查询串。

    直接拼 `f"file:{p}?mode=ro"` 时，文件名里的 `?` / `#` 会被 SQLite 当作查询串或
    片段分隔符：`kb.sqlite?mode=rwc#` 既能绕开 `mode=ro`，也能让连接指向另一个文件。
    `Path.as_uri()` 会编码这些字符，是唯一可靠的写法。
    """
    return Path(path).resolve().as_uri() + "?mode=ro"


def rwc_uri(path: Path | str) -> str:
    """可读写 SQLite URI（不存在则建）：与 `ro_uri` 同一编码理由。

    `f"file:{p}?mode=rwc"` 遇到文件名里的 `?` / `#` / 空格会连到另一个文件或丢掉后缀，
    写库工具（`refresh.copy_vec`）必须走这里，别自己拼查询串。
    """
    return Path(path).resolve().as_uri() + "?mode=rwc"


def connect(db_path: Path | str | None = None, *, create: bool = True,
            readonly: bool = False) -> sqlite3.Connection:
    """连接数据库；create=True 时自动建库并跑迁移。

    readonly=True 以 `mode=ro` 打开（不建库、不迁移、不写 WAL）：只读工具（如 purge_origin）
    用它在"只查询、绝不改库"的场景下工作。
    create=False 且文件不存在时直接报错——sqlite3.connect 默认会新建空库，
    参数写错就会悄悄生成一个空文件，直到"表不存在"才暴露。
    """
    path = Path(db_path or config.DB_PATH)
    # 2026-12-10 评审 C8：未设 KB_CORPUS_ROOT 时 config 保留占位默认（导入期不能炸，
    # CI 的"包可导入"就依赖这点），DB_PATH 于是变成相对路径 `<CORPUS_ROOT>/…/kb.sqlite`。
    # 旧实现在这里 create=True → mkdir + 跑全部迁移，在 cwd 下建出空库并报"成功"，
    # 与 README"未设时工具直接报路径不存在（快速失败）"相反。占位符一律拒开。
    if "<" in str(path) or ">" in str(path):
        raise RuntimeError(
            f"数据库路径仍是占位符字面量 {str(path)!r}："
            "请先设置 KB_CORPUS_ROOT / KB_BUILD_DIR / KB_DB 为真实绝对路径（见 README 环境变量表）")
    if not path.exists() and not create:
        raise FileNotFoundError(f"数据库不存在：{path}")
    if readonly:
        if not path.exists():
            raise FileNotFoundError(f"数据库不存在：{path}")
        conn = sqlite3.connect(ro_uri(path), uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    # busy_timeout 必须先设：journal_mode 切换本身要拿写锁，并发打开时没有它就直接报 locked
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")   # kb.sqlite 是事实源，断电不丢已提交事务
    conn.execute("PRAGMA foreign_keys = ON")
    if create:
        migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """按 schema_version 逐个应用未落地的迁移（每项都幂等）。"""
    _apply_migrations(conn)


def split_sql(sql: str) -> list[str]:
    """把 SQL 脚本拆成单句：跳过 `--`/`/* */` 注释，引号内的 `;` 不算分隔符。

    为什么要拆：`executescript` 在执行前会隐式 COMMIT，迁移的事务性会被它顶掉；
    改成逐句 `execute` 才能让"迁移体 + 版本记账"待在同一个事务里。
    """
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:      # SQL 里 '' / "" 是转义
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            buf.append(" ")
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            buf.append(" ")
            continue
        if ch in "'\"`":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def exec_script(conn: sqlite3.Connection, sql: str, *, skip_pragma: bool = True) -> int:
    """逐句执行脚本（事务安全版 executescript）。返回实际执行的语句数。"""
    n = 0
    for stmt in split_sql(sql):
        if skip_pragma and stmt.lstrip().upper().startswith("PRAGMA"):
            continue
        conn.execute(stmt)
        n += 1
    return n


def _read_schema(name: str) -> str:
    return (SCHEMA_FILE.parent / name).read_text(encoding="utf-8")


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == column for r in rows)


def _check_columns(conn: sqlite3.Connection, table: str, cols) -> None:
    """拼 INSERT 的列名白名单校验（L7）：列名只来自调用方 dict 的 key。

    代码里所有列名都是字面量，但 `upsert_document(row)` / `record_batch(**kw)` 的 key
    是调用方给的——拼进 SQL 前先对一次 `PRAGMA table_info`，拼错了要在拼 SQL 时报
    明确的列名错误，而不是让 SQLite 报 "no such column" 或把值塞错列。
    """
    allowed = {r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')}
    bad = [c for c in cols if c not in allowed]
    if bad:
        raise ValueError(f"{table}: 未知列 {bad}；可用列 {sorted(allowed)}")


# 注意：`_ensure_parent_dir`（迁移 002）的**函数体**不能改——迁移 checksum 是函数源码
# 的 sha256，改注释都会让已上线库开库时 RuntimeError（要演进只能新增迁移）。它里面
# 用 f-string 拼 `status.CLASSIFIED` / `config.QUARANTINE_PREFIX` 两个常量，风险仅是
# "常量里混进单引号会打断 DDL"，由 `tests/test_db_migrations.py` 的常量断言兜住。
def _ensure_parent_dir(conn: sqlite3.Connection) -> None:
    """补 parent_dir（父目录名）字段 + 可入库清单视图（002）。"""
    if not _column_exists(conn, "source_documents", "parent_dir"):
        conn.execute("ALTER TABLE source_documents ADD COLUMN parent_dir TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sd_parent ON source_documents(parent_dir)")
    # 注意：本迁移已上线，视图定义不得再改；口径要演进必须新增迁移。
    conn.execute("DROP VIEW IF EXISTS ingest_queue")
    conn.execute(
        f"""
        CREATE VIEW ingest_queue AS
        SELECT doc_hash, file_name, parent_dir, dir_path, ext, size_bytes,
               category, topic, sub_topic, collection, source_trust
        FROM source_documents
        WHERE status = '{status.CLASSIFIED}'
          AND dir_path NOT LIKE '{config.QUARANTINE_PREFIX}%'
        """
    )


def _ensure_source_spans(conn: sqlite3.Connection) -> None:
    """补合并版"源边界"字段（003）：source_count / sources_json（见 meta/schema/003）。"""
    for col, decl in (("source_count", "INTEGER"), ("sources_json", "TEXT")):
        if not _column_exists(conn, "source_documents", col):
            conn.execute(f"ALTER TABLE source_documents ADD COLUMN {col} {decl}")


def _ensure_questions(conn: sqlite3.Connection) -> None:
    """补 questions 表 + 频次视图（004，P1-1 extract 落表）。"""
    exec_script(conn, _read_schema("004_questions.sql"))


def _ensure_labels_staging(conn: sqlite3.Connection) -> None:
    """补 labels_staging 打标暂存表（005，docs/15 §3.6——G6 通过才 merge）。"""
    exec_script(conn, _read_schema("005_labels_staging.sql"))


def _ensure_question_topic(conn: sqlite3.Connection) -> None:
    """006：questions 加题级 topic 列（LLM 打标的事实源落点，2026-11-17）。

    题级 topic 优先于文档级（build_db 重建口径：COALESCE(q.topic, sd.topic, 镜像继承)）；
    extract 落表不填（NULL），batch_label merge 填。
    """
    if not _column_exists(conn, "questions", "topic"):
        conn.execute("ALTER TABLE questions ADD COLUMN topic TEXT")


def _ensure_label_facts(conn: sqlite3.Connection) -> None:
    """007：label_facts 打标事实源 + staging/questions 伴随列（B1 修复，2026-11-19）。

    label_facts 以 q_norm_hash 为主键——重 extract 会换 qid（AUTOINCREMENT 高水位
    续号），打标事实按题干 hash 存活，extract 重切后按 hash 重挂；
    labels_staging 加 q_norm_hash 供 merge 校验题干一致性（历史 NULL 行放行）；
    questions 加 difficulty/tags（qtype 004 已有，merge 四列落库用）。
    """
    exec_script(conn, _read_schema("007_label_facts.sql"))
    if not _column_exists(conn, "labels_staging", "q_norm_hash"):
        conn.execute("ALTER TABLE labels_staging ADD COLUMN q_norm_hash TEXT")
    for col in ("prompt_tokens", "completion_tokens"):   # F5：in/out 拆分计价（bug4）
        if not _column_exists(conn, "labels_staging", col):
            conn.execute(f"ALTER TABLE labels_staging ADD COLUMN {col} INTEGER")
    for col, decl in (("difficulty", "INTEGER"), ("tags", "TEXT")):
        if not _column_exists(conn, "questions", col):
            conn.execute(f"ALTER TABLE questions ADD COLUMN {col} {decl}")


def _ensure_golden_labels(conn: sqlite3.Connection) -> None:
    """008：golden_labels 金标表（批次二 G1，G6b 门禁依据，2026-11-19）。

    键 = q_norm_hash（与 label_facts 同源，跨 extract 重切存活）；
    人工抽检经 batch_label --golden-sample/--golden-load 录入。
    """
    exec_script(conn, _read_schema("008_golden_labels.sql"))


def _ensure_review_columns(conn: sqlite3.Connection) -> None:
    """009：labels_staging 加复核三列（批次三 R1，2026-11-19）。

    逐列判存在：旧实现整脚本跳过一次后，中途失败会留下"只加了一列"的库，
    下次启动看到 review_state 就跳过，另外两列永久缺失。
    """
    for col in ("review_state", "review_model", "review_note"):
        if not _column_exists(conn, "labels_staging", col):
            conn.execute(f"ALTER TABLE labels_staging ADD COLUMN {col} TEXT")


def _ensure_batch_state(conn: sqlite3.Connection) -> None:
    """010：batches 加 state / updated_at（T11 分块提交的批次进度）。

    老行默认 completed（都是已经跑完的历史批次）；state 取值见 BATCH_STATES。
    """
    if not _column_exists(conn, "batches", "state"):
        conn.execute(f"ALTER TABLE batches ADD COLUMN state TEXT NOT NULL "
                     f"DEFAULT '{BATCH_COMPLETED}'")
    if not _column_exists(conn, "batches", "updated_at"):
        conn.execute("ALTER TABLE batches ADD COLUMN updated_at TEXT")


def _ensure_document_events(conn: sqlite3.Connection) -> None:
    """011：document_events 事件表（T12）+ 历史 note 回填。

    回填放在迁移里，是为了让"旧库第一次被新代码打开"就完成 note → 事件的一次性搬迁；
    事件写入是 INSERT OR IGNORE，重复跑不会重复记。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS document_events (
          id        INTEGER PRIMARY KEY AUTOINCREMENT,
          doc_hash  TEXT NOT NULL,
          kind      TEXT NOT NULL,
          payload   TEXT NOT NULL DEFAULT '{}',
          at        TEXT NOT NULL,
          UNIQUE (doc_hash, kind, payload)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_de_doc  ON document_events(doc_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_de_kind ON document_events(kind)")
    events.backfill(conn)


def _ensure_label_dimensions(conn: sqlite3.Connection) -> None:
    """012（T21）：标签维度扩展——questions / labels_staging 加 position/quality/canonical_q。

    - position / quality 是多选，落库为 JSON 数组字符串；
    - canonical_q 是"标准化问句"（≤60 字），供检索与去重，不同于 q_norm（去空白归一）；
    - labels_staging 另加 tag_norm_hits：本次打标被同义词归一的标签数，用于量化合并率。
    逐列判存在：迁移中断后重跑只补缺列（与 009 同口径）。
    """
    for col, decl in (("position", "TEXT"), ("quality", "TEXT"), ("canonical_q", "TEXT")):
        if not _column_exists(conn, "questions", col):
            conn.execute(f"ALTER TABLE questions ADD COLUMN {col} {decl}")
        if not _column_exists(conn, "labels_staging", col):
            conn.execute(f"ALTER TABLE labels_staging ADD COLUMN {col} {decl}")
    if not _column_exists(conn, "labels_staging", "tag_norm_hits"):
        conn.execute("ALTER TABLE labels_staging ADD COLUMN tag_norm_hits INTEGER")


def _ensure_label_taxonomy(conn: sqlite3.Connection) -> None:
    """013（T24）：标签配置表 label_taxonomy + 从 meta/tag_vocab.yaml 灌一二级预设。

    配置表是运行时事实源（增删/停用走 `python -m mianjing_kb.taxonomy`）；
    seed 只灌空表，已存在的 (level1, level2) 不覆盖，避免升级时冲掉人工调整。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS label_taxonomy (
          id       INTEGER PRIMARY KEY AUTOINCREMENT,
          level1   TEXT NOT NULL,
          level2   TEXT NOT NULL,
          synonyms TEXT NOT NULL DEFAULT '[]',
          enabled  INTEGER NOT NULL DEFAULT 1,
          sort     INTEGER NOT NULL DEFAULT 0,
          UNIQUE (level1, level2)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tax_l1 ON label_taxonomy(level1, sort)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tax_l2 ON label_taxonomy(level2)")
    from . import taxonomy
    taxonomy.seed(conn)


def _ensure_question_freq_view(conn: sqlite3.Connection) -> None:
    """014（Q-2，2026-11-19）：见证数口径从 `distinct doc_hash` 改为 `distinct collection`。

    `docs/03` §9.3 一直写"同一 collection 只计 1 个来源"，但 004 建视图时按 doc_hash 计数，
    同一门课 30 篇会把一道题抬成 30 个见证。本迁移重建视图，并保留 `n_distinct_docs`
    供旧报表兼容；`collection` 为空的件回退到自身 doc_hash（不能把未知来源合成 1 个）。
    """
    conn.execute("DROP VIEW IF EXISTS question_freq")
    conn.execute(
        """
        CREATE VIEW question_freq AS
        SELECT q.q_norm_hash,
               MIN(q.q_norm) AS sample_q,
               COUNT(*) AS n_docs,
               COUNT(DISTINCT q.doc_hash) AS n_distinct_docs,
               COUNT(DISTINCT COALESCE(NULLIF(TRIM(sd.collection), ''),
                                       'doc:' || q.doc_hash)) AS n_distinct_collections
        FROM questions q
        LEFT JOIN source_documents sd ON sd.doc_hash = q.doc_hash
        GROUP BY q.q_norm_hash
        HAVING COUNT(DISTINCT COALESCE(NULLIF(TRIM(sd.collection), ''),
                                       'doc:' || q.doc_hash)) >= 2
        ORDER BY n_distinct_collections DESC
        """
    )


def _ensure_document_products(conn: sqlite3.Connection) -> None:
    """015（Q-3，2026-11-19）：document_products 产物台账，支持增量接入。

    一行 = 一个输入身份（源 doc_hash 或孤儿 md 的 `md-mirror:` hash）的**处理结果**：
    - `text_source`：md | source | orphan（P0-1 单身份下，"题从哪份文本抽的"落成事实）；
    - `input_size` / `input_mtime`：增量判据（没变就跳过，不重算 hash）；
    - `questions_n` / `extracted_at`：0 题的件也算"处理过"，否则增量会每次重试；
    - `indexed_at`：进检索库时间（refresh 写；当前先留 NULL）。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS document_products (
          doc_hash      TEXT PRIMARY KEY,
          md_rel        TEXT,
          md_hash       TEXT,
          text_source   TEXT NOT NULL,
          gate_verdict  TEXT,
          questions_n   INTEGER NOT NULL DEFAULT 0,
          input_size    INTEGER,
          input_mtime   REAL,
          extracted_at  TEXT,
          indexed_at    TEXT,
          updated_at    TEXT NOT NULL,
          CHECK (text_source IN ('md', 'source', 'orphan'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dp_source ON document_products(text_source)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dp_md     ON document_products(md_rel)")


def _ensure_stable_question_keys(conn: sqlite3.Connection) -> None:
    """016（T29）：稳定键 `q_key=(doc_hash,q_norm_hash)` + 增量依赖/候选表。

    现状 `qid` 是 AUTOINCREMENT 行号，extract 重切就漂移；T29 把跨库引用改为 q_key。
    历史库存在同文档同题重复（chunker 重复产出），先按"答案最长"保留一条，再建唯一索引；
    这是身份收口的前置条件，否则 q_key 不唯一，向量/标签外键无法成立。
    """
    if not _column_exists(conn, "questions", "q_key"):
        conn.execute("ALTER TABLE questions ADD COLUMN q_key TEXT")
    conn.execute(
        "UPDATE questions SET q_key = doc_hash || ':' || "
        "CASE WHEN COALESCE(q_norm_hash,'')='' THEN 'seq:' || seq ELSE q_norm_hash END "
        "WHERE COALESCE(q_key,'')=''")
    conn.execute(
        "DELETE FROM questions WHERE qid IN ("
        " SELECT qid FROM ("
        "  SELECT qid, ROW_NUMBER() OVER (PARTITION BY q_key "
        "         ORDER BY LENGTH(COALESCE(a_text,'')) DESC, qid) AS rn"
        "  FROM questions"
        " ) WHERE rn > 1"
        ")")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_questions_qkey ON questions(q_key)")

    if not _column_exists(conn, "question_variants", "q_key"):
        conn.execute("ALTER TABLE question_variants ADD COLUMN q_key TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_var_qkey ON question_variants(q_key)")
    conn.execute(
        "UPDATE question_variants SET q_key = ("
        " SELECT q.q_key FROM questions q WHERE q.doc_hash=question_variants.doc_hash "
        " AND CAST(q.seq AS TEXT)=question_variants.question_no LIMIT 1"
        ") WHERE COALESCE(q_key,'')=''")

    dep_row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='canonical_dependents'").fetchone()
    dep_is_view = bool(dep_row and dep_row[0] == "view")
    if not dep_is_view:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS canonical_dependents (
              canonical_id TEXT NOT NULL,
              q_key        TEXT NOT NULL,
              doc_hash     TEXT NOT NULL,
              collection   TEXT,
              PRIMARY KEY (canonical_id, q_key)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cd_canon ON canonical_dependents(canonical_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cd_doc ON canonical_dependents(doc_hash)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS merge_candidates (
          q_key        TEXT PRIMARY KEY,
          canonical_id TEXT NOT NULL,
          similarity   REAL NOT NULL,
          status       TEXT NOT NULL DEFAULT 'pending',
          created_at   TEXT NOT NULL,
          updated_at   TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mc_canon ON merge_candidates(canonical_id)")
    # 全量 canonical 已存在时，把现有 variant 回填成 dependent（witness 的增量来源）。
    # 034 起 canonical_dependents 可能是视图（由 question_variants 派生），跳过物理回填。
    if not dep_is_view:
        conn.execute(
            "INSERT OR IGNORE INTO canonical_dependents(canonical_id,q_key,doc_hash,collection) "
            "SELECT v.canonical_id, v.q_key, v.doc_hash, COALESCE(v.collection,'') "
            "FROM question_variants v WHERE COALESCE(v.q_key,'')!=''")
    # 去重会删掉重复题行；它们的 variant 已成为孤儿，必须一起收口，
    # 否则 variant 仍指向不存在的 q_key，manifest 回滚/witness 会算错。
    conn.execute(
        "DELETE FROM question_variants WHERE COALESCE(q_key,'')='' "
        "OR q_key NOT IN (SELECT q_key FROM questions)")
    if not dep_is_view:
        conn.execute(
            "DELETE FROM canonical_dependents WHERE q_key NOT IN (SELECT q_key FROM questions)")
    conn.execute(
        "DELETE FROM canonical_questions WHERE canonical_id NOT IN "
        "(SELECT DISTINCT canonical_id FROM question_variants)")
    conn.execute(
        "UPDATE canonical_questions SET witness=("
        " SELECT COUNT(DISTINCT COALESCE(NULLIF(TRIM(collection),''),"
        "        'doc:'||doc_hash)) FROM canonical_dependents cd "
        " WHERE cd.canonical_id=canonical_questions.canonical_id)")



def _ensure_label_facts_hardening(conn: sqlite3.Connection) -> None:
    """017：label_facts 加固——唯一约束、归一版本/快照、标注溯源。

    主键仍是 q_norm_hash（内容键，跨文档复用）；不迁移到 q_key。历史事实保持可用，
    只补元数据；q_norm_sample 为归一后题干快照，归一器升级时可据此重算 hash 并迁移。
    """
    for col, decl in (("normalizer_version", "TEXT"), ("q_norm_sample", "TEXT"),
                      ("source", "TEXT"), ("labeled_at", "TEXT"),
                      ("confidence", "REAL")):
        if not _column_exists(conn, "label_facts", col):
            conn.execute(f"ALTER TABLE label_facts ADD COLUMN {col} {decl}")
    # 历史行：版本记为当前口径，快照尽量从现存题目回填，来源/时间可按既有 merge 事实补齐。
    conn.execute(
        "UPDATE label_facts SET normalizer_version=? WHERE normalizer_version IS NULL",
        (config.NORMALIZER_VERSION,))
    conn.execute(
        "UPDATE label_facts SET q_norm_sample=("
        " SELECT q.q_norm FROM questions q WHERE q.q_norm_hash=label_facts.q_norm_hash LIMIT 1"
        ") WHERE q_norm_sample IS NULL")
    conn.execute("UPDATE label_facts SET source=COALESCE(source,'model') WHERE source IS NULL")
    conn.execute("UPDATE label_facts SET labeled_at=COALESCE(labeled_at, merged_at) "
                 "WHERE labeled_at IS NULL")
    # 旧库若没在主键上约束，先按"merged_at 最新"留一行，再建唯一索引；有主键时查询为空。
    dup = conn.execute(
        "SELECT q_norm_hash FROM label_facts GROUP BY q_norm_hash HAVING COUNT(*) > 1").fetchall()
    for r in dup:
        conn.execute(
            "DELETE FROM label_facts WHERE q_norm_hash=? AND rowid NOT IN ("
            " SELECT rowid FROM label_facts WHERE q_norm_hash=? "
            " ORDER BY merged_at DESC, rowid DESC LIMIT 1)",
            (r[0], r[0]))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_label_facts_q_norm_hash "
                 "ON label_facts(q_norm_hash)")


def _init_schema(conn: sqlite3.Connection) -> None:
    """001：基础表（source_documents / batches 等）。脚本本身 IF NOT EXISTS，可直接重放。"""
    exec_script(conn, SCHEMA_FILE.read_text(encoding="utf-8"))


def _ensure_answer_state(conn: sqlite3.Connection) -> None:
    """018：空答案成因标记 —— questions.answer_state。

    值域（由 `python -m mianjing_kb.answer_state --apply` 回填）：
    - `ok`              原文有答案；
    - `no_answer_source` 源文档本身只列问题（面经回忆/题库清单），不是切块缺陷；
    - `boundary_gap`    同文档多数题有答案、此题却空 —— 疑似切块错位/答案被邻题吃掉；
    - `toc_noise`       目录区/清单区整段推入的伪题（连续空答案且标题式）。
    抽检统计必须按本列分层：`no_answer_source` 不进"答案缺失"缺陷率。
    """
    if not _column_exists(conn, "questions", "answer_state"):
        conn.execute("ALTER TABLE questions ADD COLUMN answer_state TEXT")


def _ensure_answer_source(conn: sqlite3.Connection) -> None:
    """019：补答溯源 —— questions.answer_source / answer_model / answered_at。

    `answer_source` 取值：`''`（原文赛道，从未改过）、`llm`（本地模型补答）。
    补答必须留痕：`a_text` 里混入模型生成内容后，抽检与回滚都要能一次筛出来。
    """
    if not _column_exists(conn, "questions", "answer_source"):
        conn.execute("ALTER TABLE questions ADD COLUMN answer_source TEXT DEFAULT ''")
    if not _column_exists(conn, "questions", "answer_model"):
        conn.execute("ALTER TABLE questions ADD COLUMN answer_model TEXT")
    if not _column_exists(conn, "questions", "answered_at"):
        conn.execute("ALTER TABLE questions ADD COLUMN answered_at TEXT")


def _ensure_gate_md_hash(conn: sqlite3.Connection) -> None:
    """020：门禁结论绑定 md 内容指纹 —— gate_results.md_hash（审计候选 #27）。

    pass 只对被判定时的那份 md 字节有效；extract 前置过滤按当前 md 的 sha256
    比对，内容变了（OCR 合并 / 懒图重写 / 手改）而门禁没重跑 → 按陈旧结论拒抽。
    历史行 md_hash 为 NULL：无法证明新鲜度，--require-gate 时同样按陈旧处理，
    默认模式保持旧行为（有 pass 即放行），由操作者重跑 gate --audit 补齐。
    """
    if not _column_exists(conn, "gate_results", "md_hash"):
        conn.execute("ALTER TABLE gate_results ADD COLUMN md_hash TEXT")


def _ensure_llm_attempts(conn: sqlite3.Connection) -> None:
    """021：LLM 失败尝试计数（2026-12-10 评审 M14）。

    失败题在成功前没有 labels_staging 行，所以计数不能放 staging（否则永远记不到失败）。
    独立小表按 (qid, phase) 记次数：重跑时选题按上限跳过，避免每轮把上一轮全部失败题
    重新提交并重新计费。phase = 'label' | 'review'。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS llm_attempts ("
        " qid INTEGER NOT NULL, phase TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,"
        " last_error TEXT, updated_at TEXT,"
        " PRIMARY KEY (qid, phase))")


def _ensure_cd_qkey_index(conn: sqlite3.Connection) -> None:
    """022：`canonical_dependents.q_key` 补索引（2026-12-10 评审 M10）。

    表上原有 `idx_cd_canon`(canonical_id) / `idx_cd_doc`(doc_hash)，而 `rag_contexts`
    每次都是按 `q_key IN (...)` 反查所属簇——没有索引就是全表扫。这是纯加速，不动数据。
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "canonical_dependents" in tables:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cd_qkey ON canonical_dependents(q_key)")


def _ensure_question_freq_n_docs(conn: sqlite3.Connection) -> None:
    """023：`question_freq.n_docs` 与 `n_distinct_docs` 口径统一（2026-12-10 评审 L9）。

    016 的 `uq_questions_qkey(doc_hash, q_norm_hash)` 落地后，一道题在一篇文档里最多一行，
    所以 `COUNT(*)` 与 `COUNT(DISTINCT q.doc_hash)` 恒等；原视图并列这两列，任何拿它们
    做差/做比的报表都会把 0 差值误读成"同文档内有重复题"。这里直接把 `n_docs` 定义成
    distinct 文档数：两列恒等且语义明确，旧读数不受影响。
    其余列与 HAVING（014 口径：见证按 collection 计）保持不变。
    """
    conn.execute("DROP VIEW IF EXISTS question_freq")
    conn.execute(
        """
        CREATE VIEW question_freq AS
        SELECT q.q_norm_hash,
               MIN(q.q_norm) AS sample_q,
               COUNT(DISTINCT q.doc_hash) AS n_docs,
               COUNT(DISTINCT q.doc_hash) AS n_distinct_docs,
               COUNT(DISTINCT COALESCE(NULLIF(TRIM(sd.collection), ''),
                                       'doc:' || q.doc_hash)) AS n_distinct_collections
        FROM questions q
        LEFT JOIN source_documents sd ON sd.doc_hash = q.doc_hash
        GROUP BY q.q_norm_hash
        HAVING COUNT(DISTINCT COALESCE(NULLIF(TRIM(sd.collection), ''),
                                       'doc:' || q.doc_hash)) >= 2
        ORDER BY n_distinct_collections DESC
        """
    )


def _ensure_governed_snapshots(conn: sqlite3.Connection) -> None:
    """025：`governed_snapshots`——治理字段的可重算快照（T43 方案 A）。

    重抽换血时"旧题的标签/补答溯源对不上新题"一直靠 `_prepare_rows_preserving_state`
    的 fail-closed 拦着（T41：784 篇不许替换）。拦截保证不丢数据，代价是这些文档永远
    不能重切，缺口只会越积越多。

    方案 A 把它降级成"可重算"：替换**之前**把旧题的治理字段落进这张表
    （键 `doc_hash + q_norm_hash + q_text`），替换**之后**由 `remap_state.reattach`
    按「精确 hash > 包含 > 文本相似度」挂回新题。表在，拦截只剩"快照没写成功"这一种；
    表不在（旧库未迁移到 025）仍维持原 fail-closed。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS governed_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_hash TEXT NOT NULL,
            q_norm_hash TEXT NOT NULL DEFAULT '',
            qid INTEGER,
            q_text TEXT NOT NULL,
            fields TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            applied_at TEXT,
            applied_qid INTEGER,
            applied_how TEXT,
            applied_score REAL,
            UNIQUE (doc_hash, q_norm_hash, q_text)
        )
        """
    )
    # 待重挂查询走"按文档取未应用行"，用部分索引；hash 索引用在"这条旧题现在还挂着没"。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_gs_pending "
        "ON governed_snapshots(doc_hash) WHERE applied_at IS NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_gs_hash ON governed_snapshots(q_norm_hash)")


def _ensure_label_facts_orphaned(conn: sqlite3.Connection) -> None:
    """024：`label_facts.orphaned_at`——题干已不在 questions 的事实登记"何时失效"。

    重切后部分打标事实的题干会消失（`docs/64 §4.20`：34 条，多为"答案片段被当题打标"
    的文本）。`label_facts` 是 T43 溯源的事实源，物理删掉就查不到"这条标是怎么来的"，
    所以改成标记：`orphaned_at` 非空即"当前无对应题干"，题干若因后续重切又出现，
    由 `batch_label.mark_orphan_facts` 把标记清回 NULL。纯加列，不动任何行。
    """
    if not _column_exists(conn, "label_facts", "orphaned_at"):
        conn.execute("ALTER TABLE label_facts ADD COLUMN orphaned_at TEXT")


def _ensure_golden_labels_provenance(conn: sqlite3.Connection) -> None:
    """026：金标的抽样框、标注方式与覆盖留档（`docs/68` §五/§六/§七）。

    三态标注（agree/disagree/skip）把"这条金标是怎么来的"变成了门禁输入：
    `agree` 是人确认了模型预测，`disagree` 是人改判，盲标是没见过预测直接填——
    三者的可信度不同，混在一起算一个 `topic_acc` 会系统性偏高。原先表里没有这些列，
    门禁只能吃一个无从拆解的数字。

    - `sample_source`：抽样框。`staging_sample`（早期从 `labels_staging` 抽）与
      `questions_export`（从 `questions` 导出）总体不同，合并统计有选择偏差。
    - `verdict`：`agree` / `disagree` / `gold`（直接填 gold，含盲标与全部历史行）。
    - `blind`：1=标注时未见模型预测（首轮即盲的随机子集），用于估计锚定偏差。
    - `updated_at`：覆盖回灌的改动时间；`created_at` 保持**首次**标注时间——
      原 `INSERT OR REPLACE` 每次重灌都会把 `created_at` 重置成当前时间。
    - `golden_labels_history`：覆盖前把旧行整行留档，纠错可回溯（`docs/68` §7.1 方案 C）。

    存量行按事实回填：早期 60 条出自 `--golden-sample`（staging 抽样）、人工直接填 gold，
    不猜 agree/disagree——CSV 通道把 `current_*` 只当参照列，人并没有"确认预测"这个动作。
    三列都带 NOT NULL DEFAULT，存量行由 SQLite 直接填默认值，不需要额外 UPDATE，
    也不给"忘记写这三列"的插入留 NULL 口子（`g6b_golden` 不必再兜 NULL）。
    """
    for col, decl in (("sample_source", "TEXT NOT NULL DEFAULT 'staging_sample'"),
                      ("verdict", "TEXT NOT NULL DEFAULT 'gold'"),
                      ("blind", "INTEGER NOT NULL DEFAULT 0"),
                      ("updated_at", "TEXT")):
        if not _column_exists(conn, "golden_labels", col):
            conn.execute(f"ALTER TABLE golden_labels ADD COLUMN {col} {decl}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS golden_labels_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            q_norm_hash TEXT NOT NULL,
            q_text TEXT,
            topic_gold TEXT,
            qtype_gold TEXT,
            difficulty_gold INTEGER,
            annotator TEXT,
            created_at TEXT,
            sample_source TEXT,
            verdict TEXT,
            blind INTEGER,
            replaced_at TEXT NOT NULL,
            replaced_by TEXT,
            reason TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_glh_hash "
                 "ON golden_labels_history(q_norm_hash)")


def _ensure_golden_label_dim_verdicts(conn: sqlite3.Connection) -> None:
    """027：维度级判定列（`docs/68` §9.3③/T97）。

    `verdict` 是**行级**且由 topic 决定，于是"topic 判对、只有 qtype/difficulty 判错"的行
    既写不进去（`--golden-overwrite` 见新行 verdict=agree 就拒），也读不出来（库里只剩一个
    字节的结论）。三列把每维的判断分开存：`agree` / `disagree` / `skip` / `keep`
    （`keep`=覆盖时保留既有 gold，专门用来只改一维而不动其余两维）。

    存量行为 NULL：含义是"未记录维度级判断"，读侧退回行级 `verdict`，不猜。
    `golden_labels_history` 同样加三列，覆盖前的旧判断才有得比。
    """
    for col in ("topic_verdict", "qtype_verdict", "difficulty_verdict"):
        if not _column_exists(conn, "golden_labels", col):
            conn.execute(f"ALTER TABLE golden_labels ADD COLUMN {col} TEXT")
        if not _column_exists(conn, "golden_labels_history", col):
            conn.execute(f"ALTER TABLE golden_labels_history ADD COLUMN {col} TEXT")


def _ensure_golden_human_confirm(conn: sqlite3.Connection) -> None:
    """028：金标人工确认留痕（2026-12-15）。

    `golden_labels.annotator` 记的是**谁把行写进库**（历史批次是 `assistant-review`，
    即 agent 产出的标注），并不等于"人看过并认可"。人工复核过的那批如果只留在仓库外的
    CSV 里，库里就永远看不出哪些行有人背书——`annotator` 全量是 `assistant-review` 时，
    "人确认过"这件事在数据侧不可审计。

    两列与 `annotator` 分开存，谁写库、谁确认互不覆盖：
    `human_confirmed_at` = 人确认的时间（空 = 未经人工确认），
    `human_confirmer`    = 确认人/凭据标识（如 CSV 文件名 + 标注人）。
    门禁不改判（G6b 仍只看 gold 与预测），只在 detail 里把确认覆盖率显式报出来。
    """
    for col in ("human_confirmed_at", "human_confirmer"):
        if not _column_exists(conn, "golden_labels", col):
            conn.execute(f"ALTER TABLE golden_labels ADD COLUMN {col} TEXT")


def _ensure_answer_confirm(conn: sqlite3.Connection) -> None:
    """030：补答转正的人工留痕（2026-12-15）。

    `answer_source='llm'` 只说明"这条答案来自模型且被复核过"，**谁在何时复核的**没有落处
    ——`answer_backfill --accept` 跑完只改来源，审计时只能翻终端历史。与 028 给金标加
    `human_confirmed_at`/`human_confirmer` 是同一个缺口、同一套解法：

    - `answer_confirmed_at` = 转正时间（空 = 未经人工确认的 `llm`，即历史批次）；
    - `answer_confirmer`   = 确认人/批次标识（`--confirmer` 传什么就记什么）。

    两列与 `answer_source` 分开：来源说"答案从哪来"，这两列说"谁背书"，
    回滚（`reject()`）时一并清空——同一条答案被驳回后，原先的背书自然失效。
    """
    for col in ("answer_confirmed_at", "answer_confirmer"):
        if not _column_exists(conn, "questions", col):
            conn.execute(f"ALTER TABLE questions ADD COLUMN {col} TEXT")


def _ensure_question_source_batch(conn: sqlite3.Connection) -> None:
    """031：补题来源标记（2026-12-16）。

    外挂补漏工具（mj-chunk-repair）导入的题目带 `source_batch='mjrepair-fill'`；
    抽取器重抽同一篇文档时按该列区分"可替换的抽取行"与"需保留的补充行"，
    导入器也靠它判断目标库是否具备来源隔离能力。老库补列即可，已是 NULL 的行
    语义不变（= 主抽取器产出）。
    """
    if not _column_exists(conn, "questions", "source_batch"):
        conn.execute("ALTER TABLE questions ADD COLUMN source_batch TEXT")


def _ensure_q_reject_log(conn: sqlite3.Connection) -> None:
    """029：补答拒绝留痕（2026-12-15）。

    `answer_state='rejected'` 表示"人工判定不补答"，但**为什么不补**原先只写在仓库外的
    一次性脚本注释里。半年后回看只有状态、没有理由，等于把这条结论变成黑盒；
    重新评估"要不要补"时也无从下手。

    一行一条判定：`qid` + `reason`（自由文本）+ `source`（谁判的：`manual` / 工具名）
    + `created_at`。不设外键到 questions：题被退役重抽后 qid 会变，历史判定仍应可查。
    `qid` 上加索引，因为回滚/复核都按 qid 查。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS q_reject_log ("
        " qid INTEGER NOT NULL,"
        " reason TEXT NOT NULL,"
        " source TEXT NOT NULL DEFAULT 'manual',"
        " created_at TEXT NOT NULL,"
        " PRIMARY KEY (qid, created_at))")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_q_reject_log_qid ON q_reject_log(qid)")


def _ensure_answer_overlay(conn: sqlite3.Connection) -> None:
    """032：人工择优答案覆盖表（2026-12-16 外部复核 P0-1）。

    P12 Tier B 退役时把 13 条更完整的答案人工择优合并进了保留方的 `questions.a_text`
    （clean 7 / rest2 4 / rest3 2），但 `extract.store` 的重抽规则是"新源答案非空则以
    源文为准"，保留方一重抽就退回截断版。事实行不在题目行上：以稳定身份 `q_key` 为键
    存最终答案正文，`extract.store` 写完新题后按 `q_key` 覆写回 `questions.a_text`。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS answer_overlay ("
        " q_key TEXT PRIMARY KEY,"
        " q_norm_hash TEXT NOT NULL,"
        " a_text TEXT NOT NULL,"
        " a_text_sha256 TEXT NOT NULL,"
        " batch TEXT NOT NULL,"
        " note TEXT,"
        " created_at TEXT NOT NULL)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_answer_overlay_hash ON answer_overlay(q_norm_hash)")


def _ensure_audit_chain(conn: sqlite3.Connection) -> None:
    """033：审计链补齐（2026-12-16 外部复核 P1）。

    - `q_reject_log` 加 `q_key`、`q_text`：原表只记 qid，重抽后 qid 会变，半年后看驳回理由
      对不上题。迁移时按现存 `questions` 回填一次（题已删的只能留 qid，不猜）。
    - `golden_labels_history` 加 `human_confirmed_at`/`human_confirmer`：028 只给
      `golden_labels` 加了人工确认列，覆盖金标时旧行留档却不带"谁确认过"，覆盖后就查不到。
    - `question_noise`（2026-11-24 历史归档表，与 questions 同构）补 030/031 新增三列
      （`answer_confirmed_at`/`answer_confirmer`/`source_batch`）；该表不在迁移里建，
      只在已存在时补列（新库没有它）。
    """
    for col in ("q_key", "q_text"):
        if not _column_exists(conn, "q_reject_log", col):
            conn.execute(f"ALTER TABLE q_reject_log ADD COLUMN {col} TEXT")
    conn.execute(
        "UPDATE q_reject_log SET "
        " q_key=COALESCE(q_key, (SELECT q.q_key FROM questions q WHERE q.qid=q_reject_log.qid)),"
        " q_text=COALESCE(q_text, (SELECT q.q_text FROM questions q WHERE q.qid=q_reject_log.qid))"
        " WHERE q_key IS NULL AND EXISTS "
        " (SELECT 1 FROM questions q WHERE q.qid=q_reject_log.qid)")
    for col in ("human_confirmed_at", "human_confirmer"):
        if not _column_exists(conn, "golden_labels_history", col):
            conn.execute(f"ALTER TABLE golden_labels_history ADD COLUMN {col} TEXT")
    has_noise = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='question_noise'").fetchone()
    if has_noise:
        for col in ("answer_confirmed_at", "answer_confirmer", "source_batch"):
            if not _column_exists(conn, "question_noise", col):
                conn.execute(f"ALTER TABLE question_noise ADD COLUMN {col} TEXT")


def _ensure_record_status_and_dependents_view(conn: sqlite3.Connection) -> None:
    """034：题记录状态软退役 + canonical_dependents 改视图 + question_freq 排噪。

    - `questions.record_status`：`active`（有效题）/ `excluded`（非题：rejected/toc_noise）/
      `retired`（软退役：源文档已 superseded/absent/rejected/quarantined）。
      执行顺序先按 answer_state 标 excluded，再把已退役源文档下的题标 retired（后者优先）。
      保留 `answer_state` 历史值兼容旧工具，但 canonical/question_freq 以 record_status 为准。
    - `canonical_dependents` 的列全部包含在 `question_variants` 里，改为视图，消除双写；
      旧表数据由 question_variants 直接派生。
    - `question_freq` 视图只统计 record_status='active' 的题，目录噪声/驳回不再算高频题。
    """
    if not _column_exists(conn, "questions", "record_status"):
        conn.execute("ALTER TABLE questions ADD COLUMN record_status TEXT NOT NULL DEFAULT 'active'")
    conn.execute(
        "UPDATE questions SET record_status='excluded' "
        "WHERE COALESCE(record_status,'active')='active' "
        "AND COALESCE(answer_state,'') IN ('rejected','toc_noise')")
    conn.execute(
        "UPDATE questions SET record_status='retired' "
        "WHERE COALESCE(record_status,'active')<>'retired' "
        "AND doc_hash IN (SELECT doc_hash FROM source_documents "
        " WHERE status IN ('superseded','absent','rejected','quarantined'))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_q_record_status ON questions(record_status)")

    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='canonical_dependents'").fetchone()
    if row and row[0] == "table":
        conn.execute("DROP TABLE canonical_dependents")
    conn.execute("DROP VIEW IF EXISTS canonical_dependents")
    conn.execute(
        """
        CREATE VIEW canonical_dependents AS
        SELECT canonical_id, q_key, doc_hash, COALESCE(collection,'') AS collection
        FROM question_variants
        WHERE COALESCE(q_key,'')!=''
        """
    )
    conn.execute("DROP VIEW IF EXISTS question_freq")
    conn.execute(
        """
        CREATE VIEW question_freq AS
        SELECT q.q_norm_hash,
               MIN(q.q_norm) AS sample_q,
               COUNT(DISTINCT q.doc_hash) AS n_docs,
               COUNT(DISTINCT q.doc_hash) AS n_distinct_docs,
               COUNT(DISTINCT COALESCE(NULLIF(TRIM(sd.collection), ''),
                                       'doc:' || q.doc_hash)) AS n_distinct_collections
        FROM questions q
        LEFT JOIN source_documents sd ON sd.doc_hash = q.doc_hash
        WHERE COALESCE(q.record_status,'active')='active'
        GROUP BY q.q_norm_hash
        HAVING COUNT(DISTINCT COALESCE(NULLIF(TRIM(sd.collection), ''),
                                       'doc:' || q.doc_hash)) >= 2
        ORDER BY n_distinct_collections DESC
        """
    )


def _ensure_doc_shape_columns(conn: sqlite3.Connection) -> None:
    """035：source_documents 补文档形态启发式列（`doc_shape_guess`/`doc_shape_confidence`）。

    仅存 `chunk_seed.guess_doc_shape` 的可解释候选（非人工 gold 标签）；空串 = 尚未回填。
    回填用 `scripts/backfill_doc_shape.py`，`spot_audit` 据此按形态辅助分层。
    """
    for col, decl in (("doc_shape_guess", "TEXT NOT NULL DEFAULT ''"),
                      ("doc_shape_confidence", "TEXT NOT NULL DEFAULT ''")):
        if not _column_exists(conn, "source_documents", col):
            conn.execute(f"ALTER TABLE source_documents ADD COLUMN {col} {decl}")


MIGRATIONS = [
    ("001_init", _init_schema),
    ("002_parent_dir", _ensure_parent_dir),
    ("003_source_spans", _ensure_source_spans),
    ("004_questions", _ensure_questions),
    ("005_labels_staging", _ensure_labels_staging),
    ("006_questions_topic", _ensure_question_topic),   # 代码内迁移，无独立 .sql（见模块 docstring）
    ("007_label_facts", _ensure_label_facts),
    ("008_golden_labels", _ensure_golden_labels),
    ("009_review_columns", _ensure_review_columns),
    ("010_batches_state", _ensure_batch_state),
    ("011_document_events", _ensure_document_events),
    ("012_label_dimensions", _ensure_label_dimensions),
    ("013_label_taxonomy", _ensure_label_taxonomy),
    ("014_witness_collection", _ensure_question_freq_view),
    ("015_document_products", _ensure_document_products),
    ("016_stable_question_keys", _ensure_stable_question_keys),
    ("017_label_facts_hardening", _ensure_label_facts_hardening),
    ("018_answer_state", _ensure_answer_state),
    ("019_answer_source", _ensure_answer_source),
    ("020_gate_md_hash", _ensure_gate_md_hash),
    ("021_llm_attempts", _ensure_llm_attempts),
    ("022_cd_qkey_index", _ensure_cd_qkey_index),
    ("023_question_freq_n_docs", _ensure_question_freq_n_docs),
    ("024_label_facts_orphaned", _ensure_label_facts_orphaned),
    ("025_governed_snapshots", _ensure_governed_snapshots),
    ("026_golden_labels_provenance", _ensure_golden_labels_provenance),
    ("027_golden_label_dim_verdicts", _ensure_golden_label_dim_verdicts),
    ("028_golden_human_confirm", _ensure_golden_human_confirm),
    ("029_q_reject_log", _ensure_q_reject_log),
    ("030_answer_confirm", _ensure_answer_confirm),
    ("031_question_source_batch", _ensure_question_source_batch),
    ("032_answer_overlay", _ensure_answer_overlay),
    ("033_audit_chain", _ensure_audit_chain),
    ("034_record_status_and_dependents_view", _ensure_record_status_and_dependents_view),
    ("035_doc_shape_columns", _ensure_doc_shape_columns),
]


def _version_applied(conn: sqlite3.Connection, version: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM schema_version WHERE version=? LIMIT 1", (version,)
    ).fetchone() is not None


def _migration_checksum(fn) -> str:
    """迁移体指纹（源码 sha256 前 16 位）——2026-12-10 评审 M9。

    `schema_version` 只记版本号时，改了"重建视图"这类迁移体却忘了升版本号，老库永远
    看不到新口径，代码与库静默分叉。指纹让"体变了但版本没升"在下次开库时直接报错。
    取不到源码（lambda/C 扩展）时退化为限定名，至少能挡住改名。
    """
    import hashlib
    import inspect
    try:
        src = inspect.getsource(fn)
    except (OSError, TypeError):
        src = getattr(fn, "__qualname__", repr(fn))
    return hashlib.sha256(src.encode("utf-8")).hexdigest()[:16]


def _stored_checksum(conn: sqlite3.Connection, version: str) -> str | None:
    row = conn.execute("SELECT checksum FROM schema_version WHERE version=?",
                       (version,)).fetchone()
    return (row[0] if row else None) or None


def _begin_immediate(conn: sqlite3.Connection, retries: int = BEGIN_RETRIES) -> None:
    """拿写锁开事务；拒绝隐式提交调用方已有事务。"""
    if conn.in_transaction:
        raise RuntimeError(
            "cannot begin migration while the connection has an active transaction; "
            "commit or rollback it explicitly first"
        )
    for attempt in range(retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as ex:
            if "locked" not in str(ex).lower() or attempt == retries - 1:
                raise
            time.sleep(0.2 * (attempt + 1))


def _ensure_schema_version(conn: sqlite3.Connection) -> None:
    """保证 schema_version 存在且带 checksum / payload_checksum 列（M9 + 2026-12-22 第三批）。

    `_apply_one` 会被测试/工具直接调用（自己建两列表的场景），所以补列不能只放在
    `_apply_migrations` 里，否则那条路径 INSERT checksum 会 OperationalError。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    if not _column_exists(conn, "schema_version", "checksum"):
        # 老库/手工库补列；历史版本的 checksum 留 NULL（当时应用的是哪份迁移体已不可考，
        # 回填当前源码指纹会给出"未漂移"的假保证）。
        conn.execute("ALTER TABLE schema_version ADD COLUMN checksum TEXT")
    if not _column_exists(conn, "schema_version", "payload_checksum"):
        # .sql 载荷指纹（与函数体指纹并列）：历史行留 NULL，由 `_apply_migrations`
        # 在首次开库时补记并告警（补记前的漂移无法追溯）。
        conn.execute("ALTER TABLE schema_version ADD COLUMN payload_checksum TEXT")


# 2026-12-22 第三批：哪些迁移的 DDL 来自 `meta/schema/*.sql`（函数体指纹覆盖不到）。
# 只登记真正 `exec_script(_read_schema(...))` 的版本——003 的迁移体是纯 ALTER，
# `meta/schema/003_source_spans.sql` 没有被任何迁移读取，不登记。
MIGRATION_PAYLOADS: dict[str, tuple[str, ...]] = {
    "001_init": ("001_init.sql",),
    "004_questions": ("004_questions.sql",),
    "005_labels_staging": ("005_labels_staging.sql",),
    "007_label_facts": ("007_label_facts.sql",),
    "008_golden_labels": ("008_golden_labels.sql",),
}
ALLOW_PAYLOAD_DRIFT_ENV = "KB_ALLOW_PAYLOAD_DRIFT"


def _payload_checksum(version: str) -> str | None:
    """迁移的 .sql 载荷指纹（内容 sha256 前 16 位）；无载荷的版本返回 None。

    读不到载荷文件直接报错——载荷缺失本身就是"代码与库会分叉"的信号。
    """
    names = MIGRATION_PAYLOADS.get(version)
    if not names:
        return None
    h = hashlib.sha256()
    for name in names:
        p = SCHEMA_FILE.parent / name
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as ex:
            raise RuntimeError(
                f"迁移 {version} 的 .sql 载荷读不到：{p}（{type(ex).__name__}: {ex}）") from ex
        h.update(name.encode("utf-8") + b"\0" + text.encode("utf-8") + b"\0")
    return h.hexdigest()[:16]


def _stored_payload_checksum(conn: sqlite3.Connection, version: str) -> str | None:
    try:
        row = conn.execute("SELECT payload_checksum FROM schema_version WHERE version=?",
                           (version,)).fetchone()
    except sqlite3.OperationalError:          # 极老库还没补列
        return None
    return (row[0] if row else None) or None


def _payload_drift_allowed() -> bool:
    return os.environ.get(ALLOW_PAYLOAD_DRIFT_ENV, "").strip().lower() in {
        "1", "true", "yes", "on"}


def _apply_one(conn: sqlite3.Connection, version: str, fn, *,
               before_apply=None) -> str:
    """应用单个迁移：事务内二次校验版本 → 执行 → 记账 → 提交。返回 applied/already。

    `before_apply` 在写锁内、迁移体执行前跑（破坏性迁移的预演/放行/备份用它）。
    """
    _begin_immediate(conn)
    try:
        _ensure_schema_version(conn)
        if _version_applied(conn, version):      # 锁内二次校验：别的进程可能刚跑完
            conn.commit()
            return "already"
        if before_apply is not None:
            before_apply(conn)
        fn(conn)
        conn.execute("INSERT INTO schema_version "
                     "(version, applied_at, checksum, payload_checksum) VALUES (?, ?, ?, ?)",
                     (version, datetime.now().strftime(NOW_FMT),
                      _migration_checksum(fn), _payload_checksum(version)))
        conn.commit()
        return "applied"
    except BaseException:
        conn.rollback()
        raise


DESTRUCTIVE_MIGRATIONS = {
    "016_stable_question_keys":
        "按 q_key 去重：同一文档内同题只留答案最长的一行，其余 DELETE（不可逆）；"
        "同时删除 question_variants / canonical_dependents / canonical_questions 里"
        "对不上存活题的行（这些表的 collection 等列在 questions 里没有对应物，不可重建）",
}
ALLOW_DESTRUCTIVE_ENV = "KB_ALLOW_DESTRUCTIVE_MIGRATION"


def _db_file(conn: sqlite3.Connection) -> Path | None:
    """取 main 库文件路径（预演/备份要用；:memory: 返回 None）。"""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


def preview_destructive(conn: sqlite3.Connection, version: str) -> dict | None:
    """破坏性迁移预演：只 SELECT，不写库（2026-12-10 评审 C3）。

    非破坏性版本返回 None。接口给 `kb rehearse_migrate` 与开库前的自检共用，
    用于回答"这条迁移到底会删多少行"，而不是让调用方自己去猜。
    """
    if version not in DESTRUCTIVE_MIGRATIONS:
        return None
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(questions)")}
    if "q_key" in cols:
        expr = "COALESCE(NULLIF(q_key,''), doc_hash || ':' || " \
               "CASE WHEN COALESCE(q_norm_hash,'')='' THEN 'seq:' || seq " \
               "ELSE q_norm_hash END)"
    else:
        expr = "doc_hash || ':' || CASE WHEN COALESCE(q_norm_hash,'')='' " \
               "THEN 'seq:' || seq ELSE q_norm_hash END"
    total = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    uniq = conn.execute(
        f"SELECT COUNT(*) FROM (SELECT DISTINCT {expr} AS k FROM questions)").fetchone()[0]
    groups = conn.execute(
        f"SELECT COUNT(*) FROM (SELECT {expr} AS k FROM questions "
        f"GROUP BY k HAVING COUNT(*)>1)").fetchone()[0]
    out = {"version": version, "reason": DESTRUCTIVE_MIGRATIONS[version],
           "questions": total, "unique_keys": uniq, "duplicate_groups": groups,
           "rows_to_delete": total - uniq}
    if version == "016_stable_question_keys":
        out.update(_preview_016_dependents(conn, expr))
    return out


def _preview_016_dependents(conn: sqlite3.Connection, expr: str) -> dict:
    """预演 016 在 questions 之外还会删掉多少行（2026-12-22 评审 P0-3）。

    016 除了按 q_key 去重删题行，还会删：
      - `question_variants` 里 q_key 回填不上、或指向已删题的行；
      - `canonical_dependents`（表形态时）里 q_key 不在存活题集的行；
      - `canonical_questions` 里不再有任何存活 variant 的簇。
    `question_variants` 的 `collection` / `answering_text` 等列在 `questions` 里没有
    对应物，删掉不可重建——旧预演只数 questions，放行门与备份都漏了这一段，
    等于"门禁通过、备份照做、variant 静默丢"。

    判定口径与 016 的语句一一对应（去重取代表行的 ROW_NUMBER 规则、
    `CAST(q.seq AS TEXT)=question_no` 的回填比较、删除用的 NOT IN 语义），
    只读、不改库。
    """
    out = {"variants_rows_to_delete": 0, "dependents_rows_to_delete": 0,
           "canonical_rows_to_delete": 0, "unrecoverable_rows": 0}
    kinds = {r[0]: r[1] for r in conn.execute(
        "SELECT name, type FROM sqlite_master WHERE name IN "
        "('question_variants','canonical_dependents','canonical_questions')")}
    if "question_variants" not in kinds:
        return out
    vcols = {r[1] for r in conn.execute("PRAGMA table_info(question_variants)")}
    cte = ("WITH ranked AS (SELECT qid, doc_hash, seq, {expr} AS k, "
           "ROW_NUMBER() OVER (PARTITION BY {expr} "
           "ORDER BY LENGTH(COALESCE(a_text,'')) DESC, qid) AS rn FROM questions), "
           "keepers AS (SELECT qid, doc_hash, seq, k AS q_key FROM ranked WHERE rn=1) "
           ).format(expr=expr)
    # 016 的回填：q_key 为空的行按 (doc_hash, CAST(seq AS TEXT)=question_no) 找题；
    # 已有 q_key 的行不回填，删除时只按"是否还在存活题集里"判。
    if "q_key" in vcols:
        survives = ("((COALESCE(v.q_key,'')<>'' AND v.q_key IN (SELECT q_key FROM keepers)) "
                    "OR (COALESCE(v.q_key,'')='' AND EXISTS (SELECT 1 FROM keepers q "
                    "WHERE q.doc_hash=v.doc_hash AND CAST(q.seq AS TEXT)=v.question_no)))")
    else:
        survives = ("EXISTS (SELECT 1 FROM keepers q WHERE q.doc_hash=v.doc_hash "
                    "AND CAST(q.seq AS TEXT)=v.question_no)")
    out["variants_rows_to_delete"] = conn.execute(
        cte + f"SELECT COUNT(*) FROM question_variants v WHERE NOT ({survives})"
    ).fetchone()[0]
    if kinds.get("canonical_dependents") == "table":
        out["dependents_rows_to_delete"] = conn.execute(
            cte + "SELECT COUNT(*) FROM canonical_dependents d "
                  "WHERE d.q_key NOT IN (SELECT q_key FROM keepers)"
        ).fetchone()[0]
    if "canonical_questions" in kinds:
        # 016 在删完 variants 之后才删 canonical_questions，这里用"存活 variant"同口径。
        out["canonical_rows_to_delete"] = conn.execute(
            cte + "SELECT COUNT(*) FROM canonical_questions c WHERE c.canonical_id NOT IN "
                  f"(SELECT DISTINCT v.canonical_id FROM question_variants v WHERE {survives})"
        ).fetchone()[0]
    out["unrecoverable_rows"] = (out["variants_rows_to_delete"]
                                 + out["dependents_rows_to_delete"]
                                 + out["canonical_rows_to_delete"])
    return out


def _destructive_allowed() -> bool:
    return os.environ.get(ALLOW_DESTRUCTIVE_ENV, "").strip().lower() in {
        "1", "true", "yes", "on"}


def _destructive_guard(version: str):
    """破坏性迁移的预演 → 放行判定 → 备份，必须在写锁内、事务里做（2026-12-22 评审 P0-3）。

    旧实现把这一段放在 `_apply_one` 之前（锁外）：预演读到"0 行要删"就不设门、不备份，
    随后别的进程（extract 持 kb 锁写 questions）插进重复题，锁内的 DELETE 照样执行——
    门禁与备份都形同虚设。放进 `BEGIN IMMEDIATE` 之后，预演数字才是权威的。
    备份用独立只读连接（`backup_db` 走 ro_uri + backup API），在 RESERVED 锁下可读，
    拿到的是迁移前的已提交快照。
    """
    def guard(conn: sqlite3.Connection) -> None:
        pv = preview_destructive(conn, version)
        if not pv:
            return
        to_delete = int(pv.get("rows_to_delete") or 0) + int(pv.get("unrecoverable_rows") or 0)
        if to_delete <= 0:
            return
        if not _destructive_allowed():
            extra = ""
            if pv.get("unrecoverable_rows"):
                extra = (f"、variants {pv['variants_rows_to_delete']} 行"
                         f"、dependents {pv['dependents_rows_to_delete']} 行"
                         f"、canonical {pv['canonical_rows_to_delete']} 行"
                         "（这几张表的列在 questions 里没有对应物，删掉不可重建）")
            raise RuntimeError(
                f"破坏性迁移 {version} 需要显式放行：{pv['reason']}；"
                f"预演 {pv['questions']} 题 / 唯一键 {pv['unique_keys']} / "
                f"重复组 {pv['duplicate_groups']} / 将删除题行 {pv['rows_to_delete']} 行"
                f"{extra}。"
                f"先 `python -m mianjing_kb.rehearse_migrate --db <库>` 复核，"
                f"确认后设 {ALLOW_DESTRUCTIVE_ENV}=1 再连库（迁移前自动备份到 backups/）")
        path = _db_file(conn)
        if path is not None and path.exists():
            backup = backup_db(path)
            print(f"[migrate] 破坏性迁移 {version} 前已备份：{backup}")
    return guard


def _apply_migrations(conn: sqlite3.Connection) -> None:
    _ensure_schema_version(conn)
    conn.commit()
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_version")}
    payload_backfill: list[tuple[str, str]] = []
    for version, fn in MIGRATIONS:
        if version in applied:
            # M8：已应用且指纹一致 → 不进写锁（旧实现每次开库都对 20 个迁移各抢一次
            # BEGIN IMMEDIATE，加剧"refresh 持锁期间 intake 拿不到锁"）。
            stored = _stored_checksum(conn, version)
            if stored is not None and stored != _migration_checksum(fn):
                raise RuntimeError(
                    f"迁移 {version} 的迁移体已变更但版本号未升（库内指纹 {stored} != "
                    f"当前 {_migration_checksum(fn)}）：老库不会重跑该迁移，代码与库会静默分叉；"
                    "请新增一个版本号承载改动，不要原地改已发布迁移的函数体")
            # 2026-12-22 第三批：.sql 载荷指纹。旧实现只覆盖 Python 函数体，
            # `meta/schema/*.sql`（001/004/005/007/008 的实际 DDL）与 KB_META_DIR 指向
            # 都不受保护——改了列定义或换了 schema 目录，已上线库开库不报错、代码与库静默分叉。
            stored_payload = _stored_payload_checksum(conn, version)
            cur_payload = _payload_checksum(version)
            if stored_payload is None:
                if cur_payload is not None:
                    payload_backfill.append((version, cur_payload))
            elif cur_payload != stored_payload:
                why = (f"迁移 {version} 的 .sql 载荷已变更但版本号未升"
                       f"（库内指纹 {stored_payload} != 当前 {cur_payload}）："
                       f"meta/schema/{'/'.join(MIGRATION_PAYLOADS.get(version, ()))} 被改动，"
                       "老库不会重跑该迁移，代码与库会静默分叉。")
                if not _payload_drift_allowed():
                    raise RuntimeError(
                        why + "已发布迁移的 DDL 不要原地改——新增一个版本号承载改动；"
                        f"若确认库结构与新 DDL 一致，可设 {ALLOW_PAYLOAD_DRIFT_ENV}=1 "
                        "临时放行（只告警），或手工 UPDATE schema_version SET payload_checksum=… 重新盖章")
                print(f"[migrate][warn] {why}已按 {ALLOW_PAYLOAD_DRIFT_ENV}=1 放行",
                      file=sys.stderr)
            continue
        if version in DESTRUCTIVE_MIGRATIONS:
            # C3：破坏性迁移不再"开库即执行"。预演/放行/备份整体放进写锁内（见
            # `_destructive_guard`），有行要删就必须显式放行，放行后先热备份再动库。
            _apply_one(conn, version, fn, before_apply=_destructive_guard(version))
        else:
            _apply_one(conn, version, fn)
    if payload_backfill:
        # 历史行补记载荷指纹：补记**之前**的漂移无法追溯（当时应用的是哪份 .sql 已不可考），
        # 但从这次开库起，改动会被拦下。告警要留着，别让"补记"看起来像"已核对无漂移"。
        for version, digest in payload_backfill:
            conn.execute("UPDATE schema_version SET payload_checksum=? WHERE version=?",
                         (digest, version))
        conn.commit()
        print(f"[migrate] 已为 {len(payload_backfill)} 个历史版本补记 .sql 载荷指纹"
              f"（{', '.join(v for v, _ in payload_backfill)}）："
              "补记前的历史漂移无法追溯，从现在起改动会被拦下", file=sys.stderr)
    _validate_schema(conn)


REQUIRED = {
    "source_documents": ("doc_hash", "sha256", "src_path", "dir_path", "status",
                         "parent_dir", "source_count", "sources_json"),
    "questions": ("qid", "doc_hash", "topic", "difficulty", "tags",
                  "position", "quality", "canonical_q", "q_key",
                  "answer_state", "answer_source", "answer_model", "answered_at",
                  "source_batch", "record_status"),
    "labels_staging": ("q_norm_hash", "prompt_tokens", "completion_tokens",
                       "review_state", "review_model", "review_note",
                       "position", "quality", "canonical_q", "tag_norm_hits"),
    "label_facts": ("q_norm_hash", "topic", "normalizer_version", "q_norm_sample",
                    "source", "labeled_at", "confidence"),
    "golden_labels": ("q_norm_hash",),
    "llm_attempts": ("qid", "phase", "attempts"),
    "batches": ("batch_id", "state", "updated_at"),
    "document_events": ("doc_hash", "kind", "payload", "at"),
    "label_taxonomy": ("level1", "level2", "synonyms", "enabled", "sort"),
    "document_products": ("doc_hash", "md_rel", "md_hash", "text_source", "questions_n",
                          "input_size", "input_mtime", "extracted_at", "updated_at"),
    "canonical_dependents": ("canonical_id", "q_key", "doc_hash", "collection"),
    "merge_candidates": ("q_key", "canonical_id", "similarity", "status"),
}


def _validate_schema(conn: sqlite3.Connection) -> None:
    """迁移收尾自检：预期表/列缺一就抛错，不让半完成迁移进入正常使用。"""
    for table, cols in REQUIRED.items():
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (table,)
        ).fetchone()
        if not exists:
            raise RuntimeError(f"迁移后缺表：{table}")
        for col in cols:
            if not _column_exists(conn, table, col):
                raise RuntimeError(f"迁移后缺列：{table}.{col}")


def applied_versions(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")]


@contextmanager
def session(db_path: Path | str | None = None):
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_by_hash(conn: sqlite3.Connection, doc_hash: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM source_documents WHERE doc_hash = ?", (doc_hash,)).fetchone()


def upsert_document(conn: sqlite3.Connection, row: dict, *, overwrite: bool = False) -> str:
    """按 doc_hash 插入一条原文档记录；默认冲突时 DO NOTHING。

    旧实现无脑覆盖全部字段：调用方若拿一条已存在的 hash 再登记，会把 classified /
    superseded 重置成 pending_classify、丢掉 first_seen_at。需要改记录必须显式
    overwrite=True（如 intake 的路径迁移走单独的 UPDATE，不用本函数）。
    返回 'inserted' / 'exists'。
    """
    cols = list(row.keys())
    _check_columns(conn, "source_documents", cols)
    placeholders = ",".join("?" for _ in cols)
    action = "DO NOTHING"
    if overwrite:
        action = ("DO UPDATE SET "
                  + ",".join(f"{c}=excluded.{c}" for c in cols if c != "doc_hash"))
    sql = (f"INSERT INTO source_documents ({','.join(cols)}) VALUES ({placeholders}) "
           f"ON CONFLICT(doc_hash) {action}")
    cur = conn.execute(sql, [row[c] for c in cols])
    return "inserted" if cur.rowcount else "exists"


def record_batch(conn: sqlite3.Connection, **kw) -> None:
    """写批次摘要：普通 INSERT，batch_id 冲突直接报错，不静默覆盖上一批统计。"""
    cols = list(kw.keys())
    _check_columns(conn, "batches", cols)
    conn.execute(
        f"INSERT INTO batches ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
        [kw[c] for c in cols],
    )


def start_batch(conn: sqlite3.Connection, *, batch_id: str, root: str, mode: str,
                at: str | None = None) -> None:
    """批次开始：先落一行 state=running，后面靠分块提交更新进度（T11）。

    先落 running 的好处：中途崩溃时，库里有这批的"存在证明"与已提交条数，
    下次重扫能看出上一批是失败了还是还在跑。
    """
    conn.execute(
        "INSERT INTO batches (batch_id, created_at, root, mode, state, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (batch_id, at or datetime.now().strftime(NOW_FMT), root, mode,
         BATCH_RUNNING, at or datetime.now().strftime(NOW_FMT)),
    )


def update_batch(conn: sqlite3.Connection, batch_id: str, *, state: str | None = None,
                 note: str | None = None, **counts) -> None:
    """更新批次状态/计数（白名单字段，防止写错列名）。"""
    sets, args = [], []
    if state is not None:
        if state not in BATCH_STATES:
            raise ValueError(f"未知批次状态：{state}")
        sets.append("state=?")
        args.append(state)
    if note is not None:
        sets.append("note=?")
        args.append(note)
    for k, v in counts.items():
        if k not in _BATCH_COUNT_FIELDS:
            raise ValueError(f"不支持的批次计数字段：{k}")
        sets.append(f"{k}=?")
        args.append(v)
    sets.append("updated_at=?")
    args.append(datetime.now().strftime(NOW_FMT))
    args.append(batch_id)
    conn.execute(f"UPDATE batches SET {','.join(sets)} WHERE batch_id=?", args)


def batch_state(conn: sqlite3.Connection, batch_id: str) -> str | None:
    row = conn.execute("SELECT state FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
    return row["state"] if row else None


def count_by(conn: sqlite3.Connection, field: str) -> dict[str, int]:
    if field not in COUNT_FIELDS:
        raise ValueError(f"不支持的统计字段：{field}")
    rows = conn.execute(
        f"SELECT COALESCE({field},'<null>') AS k, COUNT(*) AS n "
        "FROM source_documents GROUP BY 1 ORDER BY n DESC"
    ).fetchall()
    return {r["k"]: r["n"] for r in rows}


_BACKUP_TS_RE = re.compile(r"-(\d{8})-(\d{6})(?:-(\d{6}))?(?:-pinned-[^/\\]*)?\.db$")


def _backup_dt(path: Path) -> datetime:
    """备份排序/分层用的时间：优先文件名里的时间戳，解析失败才退回 mtime。

    备份被还原或 touch 后 mtime 会变，文件名才是不可变的拍摄时间。
    """
    m = _BACKUP_TS_RE.search(path.name)
    if m:
        try:
            d, t, us = m.group(1), m.group(2), m.group(3) or "000000"
            return datetime.strptime(f"{d}{t}{us}", "%Y%m%d%H%M%S%f")
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime)


def _prune_backups(directory: Path, stem: str, keep: int) -> None:
    """分层保留：最近 keep 份 + 每日/每周各最新一份；pinned 永不清理。"""
    # 只清"文件"：目录（历史上有人误把备份建成同名目录）一律跳过，
    # 否则 unlink 抛 PermissionError（WinError 5）把整条写库链路带崩。
    survivors = [p for p in directory.glob(f"{stem}-*.db") if p.is_file()]
    survivors.sort(key=lambda p: (_backup_dt(p), p.name))
    if keep <= 0:
        return
    protected = set(survivors[-keep:])
    protected |= {p for p in survivors if "-pinned-" in p.name}
    now = datetime.now()
    daily_cutoff = now - timedelta(days=BACKUP_DAILY_KEEP)
    weekly_cutoff = now - timedelta(weeks=BACKUP_WEEKLY_KEEP)
    seen_days: set = set()
    seen_weeks: set = set()
    for p in reversed(survivors):
        mt = _backup_dt(p)
        if mt >= daily_cutoff:
            day = mt.date()
            if day not in seen_days:
                seen_days.add(day)
                protected.add(p)
        if mt >= weekly_cutoff:
            week = mt.isocalendar()[:2]
            if week not in seen_weeks:
                seen_weeks.add(week)
                protected.add(p)
    for old in survivors:
        if old not in protected:
            old.unlink(missing_ok=True)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _mirror_backup(dst: Path, mdir: Path, keep: int = BACKUP_KEEP) -> Path:
    """异机镜像：先写 .tmp → 校验大小与 sha256 → os.replace，避免半截文件被当成有效备份。

    失败默认抛 RuntimeError 阻断后续写库（安全优先）；设 `KB_BACKUP_MIRROR_MODE=warn`
    只告警继续（本地备份已成功）。镜像目录同样按分层策略清理非 pinned 旧文件。
    """
    target = mdir / dst.name
    stem = re.sub(r"-\d{8}-\d{6}(?:-\d{6})?(?:-pinned-.*)?$", "", dst.stem)
    tmp = mdir / f"{dst.name}.tmp-{os.getpid()}"
    try:
        mdir.mkdir(parents=True, exist_ok=True)
        # 崩溃残留的镜像临时文件（历史 pid）不会被 _prune_backups 的 *.db glob 回收，这里清掉；
        # 只清超过龄期的残留，跳过当前 pid 的临时文件，避免并发镜像备份互删。
        _cleanup_stale_tmp_files(mdir, f"{stem}-*.db.tmp-*", skip={tmp})
        shutil.copy2(dst, tmp)
        if tmp.stat().st_size != dst.stat().st_size or _file_sha256(tmp) != _file_sha256(dst):
            raise OSError("镜像校验失败（大小或 sha256 不一致）")
        os.replace(tmp, target)
    except OSError as ex:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if os.environ.get("KB_BACKUP_MIRROR_MODE", "").strip().lower() == "warn":
            print(f"[warn] 异机备份复制失败（warn 模式继续）：{target}（{ex}）",
                  file=sys.stderr)
            return target
        raise RuntimeError(f"异机备份复制失败：{target}（{ex}）") from ex
    _prune_backups(mdir, stem, keep)
    return target


def backup_db(db_path: Path | str, backup_dir: Path | str | None = None,
              keep: int = BACKUP_KEEP, label: str = "") -> Path:
    """用 SQLite backup API 给事实源做热备份（含 WAL 里已提交未 checkpoint 的数据）。

    kb.sqlite 存账本、label_facts、golden_labels 与 purge 依赖的元数据，不可重建；
    purge --apply / batch_label --merge / intake 写库前都应先调一次。
    `shutil.copy2` 只拷主文件，会漏 -wal，不能用于备份。

    保留策略分层：最近 `keep` 份 + 最近 BACKUP_DAILY_KEEP 天每天最新一份 +
    最近 BACKUP_WEEKLY_KEEP 个自然周每周最新一份；分层时间从文件名时间戳解析
    （解析不到才用 mtime）。`label` 非空时生成 `*-pinned-<label>.db` 永久快照，
    不参与自动清理（供重大操作前打标签）。
    如设置环境变量 `KB_BACKUP_MIRROR_DIR`，额外把本次备份原子复制到该异机/云盘目录
    （`.tmp` 校验后 replace；失败默认阻断，`KB_BACKUP_MIRROR_MODE=warn` 只告警）。
    注意镜像复制是写库路径里的同步操作：目标盘慢会拉长写锁持有时间；默认 fail-closed
    不回退为异步（不能把"镜像失败"变成事后才发现）。
    """
    src_path = Path(db_path)
    if not src_path.exists():
        raise FileNotFoundError(f"数据库不存在：{src_path}")
    bdir = Path(backup_dir) if backup_dir else src_path.parent / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    # 只回收超过龄期的本地临时残留；新写入中的临时文件（可能来自并发备份）不动。
    _cleanup_stale_tmp_files(bdir, f".{src_path.stem}-*.db.tmp-*")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    safe_label = re.sub(r"[^0-9A-Za-z_.\-\u4e00-\u9fff]+", "_", (label or "").strip())
    safe_label = safe_label.strip("_")[:40]
    suffix = f"-pinned-{safe_label}" if safe_label else ""
    dst = bdir / f"{src_path.stem}-{ts}{suffix}.db"
    tmp = bdir / f".{dst.name}.tmp-{os.getpid()}"
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(ro_uri(src_path), uri=True)
    try:
        out = sqlite3.connect(str(tmp))
        try:
            src.backup(out)
            qc = out.execute("PRAGMA quick_check").fetchone()
            if not qc or str(qc[0]).lower() != "ok":
                raise RuntimeError(f"备份完整性检查失败：{qc[0] if qc else 'no result'}")
        finally:
            out.close()
        os.replace(tmp, dst)
    except Exception:
        for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
            p.unlink(missing_ok=True)
        raise
    finally:
        src.close()
    _prune_backups(bdir, src_path.stem, keep)
    mirror_dir = os.environ.get("KB_BACKUP_MIRROR_DIR", "").strip()
    if mirror_dir:
        _mirror_backup(dst, Path(mirror_dir), keep=keep)
    return dst
