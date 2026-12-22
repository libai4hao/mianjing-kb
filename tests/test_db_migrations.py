# -*- coding: utf-8 -*-
"""db.migrate 回归：007 label_facts 打标事实源 + staging/questions 伴随列（B1 修复）。"""
import os
import time

import pytest

from mianjing_kb.kb import db


def _cols(conn, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_007_label_facts_migration(tmp_path):
    """007：label_facts 表 + labels_staging.q_norm_hash + questions.difficulty/tags。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "label_facts" in tables
    assert _cols(conn, "label_facts") >= {
        "q_norm_hash", "topic", "qtype", "difficulty", "tags", "merged_at",
        "normalizer_version", "q_norm_sample", "source", "labeled_at", "confidence"}
    assert "q_norm_hash" in _cols(conn, "labels_staging")
    assert {"prompt_tokens", "completion_tokens"} <= _cols(conn, "labels_staging")
    assert {"difficulty", "tags"} <= _cols(conn, "questions")
    idx = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='label_facts'")}
    assert "ux_label_facts_q_norm_hash" in idx
    conn.close()


def test_017_dedupes_legacy_label_facts_and_adds_unique_index(tmp_path):
    """旧库 label_facts 无主键且重复：017 留最新 merged_at 一行，再建唯一索引。"""
    import sqlite3
    p = tmp_path / "legacy.sqlite"
    raw = sqlite3.connect(str(p))
    raw.execute("CREATE TABLE label_facts (q_norm_hash TEXT, topic TEXT NOT NULL, "
                "qtype TEXT, difficulty INTEGER, tags TEXT, merged_at TEXT NOT NULL)")
    raw.executemany("INSERT INTO label_facts VALUES (?,?,?,?,?,?)",
                    [("h1", "old", None, None, None, "2026-01-01"),
                     ("h1", "new", None, None, None, "2026-11-01")])
    raw.commit()
    raw.close()
    conn = db.connect(p)
    assert conn.execute("SELECT COUNT(*) FROM label_facts WHERE q_norm_hash='h1'"
                        ).fetchone()[0] == 1
    assert conn.execute("SELECT topic FROM label_facts WHERE q_norm_hash='h1'"
                        ).fetchone()[0] == "new"
    conn.close()


def test_migration_idempotent(tmp_path):
    """二次连接重跑迁移不报错（幂等：IF NOT EXISTS + PRAGMA 探列）。"""
    p = tmp_path / "kb.sqlite"
    db.connect(p).close()
    conn2 = db.connect(p)
    assert conn2.execute("SELECT COUNT(*) FROM label_facts").fetchone()[0] == 0
    conn2.close()


def test_schema_version_records_all_migrations(tmp_path):
    """统一迁移口径：每次落地的版本都进 schema_version，006 也在册（不再"找不到迁移文件"）。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    versions = db.applied_versions(conn)
    assert versions == [v for v, _fn in db.MIGRATIONS]
    assert "006_questions_topic" in versions
    # 重复跑不重复记账
    db.migrate(conn)
    assert db.applied_versions(conn) == versions
    conn.close()


@pytest.mark.parametrize("column", ["answer_state", "answer_source",
                                    "answer_model", "answered_at"])
def test_schema_validation_rejects_missing_answer_governance_columns(tmp_path, column):
    """版本表声称 018/019 已应用但答案治理列缺失时，连接必须失败而不是放行。"""
    import sqlite3

    path = tmp_path / "legacy.sqlite"
    db.connect(path).close()
    raw = sqlite3.connect(str(path))
    raw.execute(f"ALTER TABLE questions DROP COLUMN {column}")
    raw.commit()
    raw.close()
    with pytest.raises(RuntimeError, match=rf"questions\.{column}"):
        db.connect(path)


def test_legacy_db_without_schema_version_is_backfilled(tmp_path):
    """老库（有表但没有 schema_version）首次连接后应补齐版本记录，且不报错。"""
    import sqlite3
    p = tmp_path / "legacy.sqlite"
    raw = sqlite3.connect(str(p))
    raw.executescript(db.SCHEMA_FILE.read_text(encoding="utf-8"))
    raw.execute("DROP TABLE IF EXISTS schema_version")      # 模拟改造前的老库
    raw.commit()
    raw.close()
    conn = db.connect(p)
    assert db.applied_versions(conn) == [v for v, _fn in db.MIGRATIONS]
    conn.close()


def _legacy_db_with_duplicate_questions(tmp_path):
    """造一个"016 还没跑 + 同文档同题重复"的老库（C3 场景）。"""
    import sqlite3
    p = tmp_path / "dup.sqlite"
    db.connect(p).close()
    raw = sqlite3.connect(str(p))
    raw.execute("DROP INDEX IF EXISTS uq_questions_qkey")
    raw.execute("DELETE FROM schema_version WHERE version='016_stable_question_keys'")
    rows = [
        ("d1", "h1", 1, "短答案"),
        ("d1", "h1", 2, "长答案，应保留"),
        ("d1", "h2", 3, "另一题"),
    ]
    for doc_hash, q_norm_hash, seq, a_text in rows:
        raw.execute(
            "INSERT INTO questions (doc_hash, q_norm_hash, seq, q_text, a_text, topic,"
            " span_start, span_end, q_norm, simhash, extracted_at) "
            "VALUES (?,?,?,?,?, '未分类', 0, 0, ?, 0, '2026-01-01T00:00:00')",
            (doc_hash, q_norm_hash, seq, f"q{seq}", a_text, f"q{seq}"))
    raw.commit()
    raw.close()
    return p


def test_016_destructive_migration_requires_explicit_flag(tmp_path, monkeypatch):
    """C3：016 会删重复题，未显式放行时必须拦下并报出预演数字。"""
    monkeypatch.delenv(db.ALLOW_DESTRUCTIVE_ENV, raising=False)
    p = _legacy_db_with_duplicate_questions(tmp_path)
    with pytest.raises(RuntimeError, match="破坏性迁移 016"):
        db.connect(p)
    with pytest.raises(RuntimeError, match=db.ALLOW_DESTRUCTIVE_ENV):
        db.connect(p)


def test_016_destructive_migration_backs_up_then_dedupes(tmp_path, monkeypatch):
    """C3：放行后先热备份、再去重；重复题只留答案最长那条。"""
    monkeypatch.setenv(db.ALLOW_DESTRUCTIVE_ENV, "1")
    p = _legacy_db_with_duplicate_questions(tmp_path)
    conn = db.connect(p)
    n = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    kept = conn.execute(
        "SELECT a_text FROM questions WHERE doc_hash='d1' AND q_norm_hash='h1'").fetchone()[0]
    conn.close()
    assert n == 2 and kept == "长答案，应保留"
    backups = list((tmp_path / "backups").glob("*.db"))
    assert backups, "破坏性迁移前必须留下热备份"


def test_preview_destructive_counts_rows(tmp_path):
    """预演接口只读：给出将删行数，且不改动库内容。"""
    import sqlite3
    p = _legacy_db_with_duplicate_questions(tmp_path)
    raw = sqlite3.connect(str(p))
    raw.row_factory = sqlite3.Row
    pv = db.preview_destructive(raw, "016_stable_question_keys")
    total_after = raw.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    raw.close()
    assert pv["questions"] == 3 and pv["rows_to_delete"] == 1
    assert pv["duplicate_groups"] == 1
    assert total_after == 3
    assert db.preview_destructive(sqlite3.connect(str(p)), "001_init") is None


def _legacy_db_with_orphan_dependents(tmp_path):
    """造一个"016 还没跑 + 题行无重复 + 但有对不上题的 variant/canonical"的老库。

    2026-12-22 评审 P0-3 场景：旧预演只数 questions（rows_to_delete=0），放行门与备份
    都跟着跳过，而 016 仍会删掉 question_variants / canonical_questions 的孤儿行——
    这些表的 collection / answering_text 在 questions 里没有对应物，删掉不可重建。
    """
    import sqlite3
    p = tmp_path / "orphan.sqlite"
    db.connect(p).close()                      # 先跑全量迁移，再把 016 摘掉重放
    raw = sqlite3.connect(str(p))
    raw.execute("DROP INDEX IF EXISTS uq_questions_qkey")
    raw.execute("DELETE FROM schema_version WHERE version='016_stable_question_keys'")
    raw.execute(
        "INSERT INTO questions (doc_hash, q_norm_hash, seq, q_text, a_text, topic,"
        " span_start, span_end, q_norm, simhash, extracted_at) "
        "VALUES ('d1','h1',1,'q1','答案','未分类',0,0,'q1',0,'2026-01-01T00:00:00')")
    raw.execute("INSERT INTO canonical_questions (canonical_id, title_norm, topic, witness, "
                "created_at, updated_at) VALUES ('c1','标题','JVM',1,'t','t')")
    raw.execute("INSERT INTO question_variants (variant_id, canonical_id, doc_hash, question_no, "
                "answering_text, collection, created_at, q_key) "
                "VALUES ('v1','c1','d1','99','手写作答','来源A','t',NULL)")
    raw.commit()
    raw.close()
    return p


def test_preview_counts_unrecoverable_dependents(tmp_path):
    """预演必须把 variants / canonical 的待删行算进"将删除"，不能只数 questions。"""
    import sqlite3
    p = _legacy_db_with_orphan_dependents(tmp_path)
    raw = sqlite3.connect(str(p))
    raw.row_factory = sqlite3.Row
    pv = db.preview_destructive(raw, "016_stable_question_keys")
    raw.close()
    assert pv["rows_to_delete"] == 0                 # 题行确实不用删
    assert pv["variants_rows_to_delete"] == 1
    assert pv["canonical_rows_to_delete"] == 1
    assert pv["unrecoverable_rows"] == 2


def test_016_gate_fires_on_unrecoverable_dependents_only(tmp_path, monkeypatch):
    """题行不删但会丢 variant/canonical 时，同样必须显式放行。"""
    monkeypatch.delenv(db.ALLOW_DESTRUCTIVE_ENV, raising=False)
    p = _legacy_db_with_orphan_dependents(tmp_path)
    with pytest.raises(RuntimeError, match="破坏性迁移 016"):
        db.connect(p)
    with pytest.raises(RuntimeError, match="variants 1 行"):
        db.connect(p)


def test_016_allows_and_backs_up_when_dependents_only(tmp_path, monkeypatch):
    """放行后仍要先热备份，再删孤儿 variant/canonical。"""
    monkeypatch.setenv(db.ALLOW_DESTRUCTIVE_ENV, "1")
    p = _legacy_db_with_orphan_dependents(tmp_path)
    conn = db.connect(p)
    assert conn.execute("SELECT COUNT(*) FROM question_variants").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM canonical_questions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    conn.close()
    assert list((tmp_path / "backups").glob("*.db")), "破坏性迁移前必须留下热备份"


def test_destructive_guard_runs_inside_write_transaction(tmp_path):
    """预演/放行/备份必须在 BEGIN IMMEDIATE 之后判定。

    旧实现放在 `_apply_one` 之前（锁外）：预演读到 0 行就不设门不备份，别的进程随后
    插进重复题，锁内的 DELETE 照样执行——门禁形同虚设。
    """
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "probe.sqlite"))
    conn.row_factory = sqlite3.Row          # db 内部按 Row 取列名
    seen = {}

    def probe(c):
        seen["in_tx"] = c.in_transaction

    db._apply_one(conn, "999_probe", lambda c: None, before_apply=probe)
    conn.close()
    assert seen["in_tx"] is True


def test_008_golden_labels_migration(tmp_path):
    """008：golden_labels 金标表（批次二 G1，键=q_norm_hash 跨重切存活）。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "golden_labels" in tables
    assert _cols(conn, "golden_labels") >= {
        "q_norm_hash", "q_text", "topic_gold", "qtype_gold",
        "difficulty_gold", "annotator", "created_at"}
    # annotator 默认 human
    conn.execute(
        "INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at) "
        "VALUES ('h1', '题干', 'JVM', '2026-11-19T00:00:00')")
    r = conn.execute("SELECT annotator FROM golden_labels WHERE q_norm_hash='h1'").fetchone()
    assert r[0] == "human"
    conn.close()


def test_009_review_columns_migration(tmp_path):
    """009：labels_staging 加复核三列（批次三 R1）。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    assert {"review_state", "review_model", "review_note"} <= _cols(conn, "labels_staging")
    # NULL = 未复核（不加 NOT NULL 默认，历史行为兼容）
    conn.execute(
        "INSERT INTO labels_staging(qid, topic, labeled_at) VALUES (1, 'JVM', 't')")
    r = conn.execute("SELECT review_state FROM labels_staging WHERE qid=1").fetchone()
    assert r[0] is None
    conn.close()


def test_connect_create_false_does_not_create_file(tmp_path):
    """评审 2026-11-19：--db 写错时不能悄悄生成空库（sqlite3.connect 默认会建）。"""
    import pytest
    missing = tmp_path / "typo.sqlite"
    with pytest.raises(FileNotFoundError):
        db.connect(missing, create=False)
    assert not missing.exists()


def test_upsert_document_does_not_reset_existing_record(tmp_path):
    """已有记录再 upsert 默认 DO NOTHING：status / first_seen_at 不能被覆盖。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    row = {"doc_hash": "h1", "sha256": "x" * 64, "file_name": "a.pdf", "src_path": "/a.pdf",
           "dir_path": "", "batch_id": "b1", "first_seen_at": "2026-11-01T00:00:00",
           "last_seen_at": "2026-11-01T00:00:00", "status": "classified"}
    assert db.upsert_document(conn, row) == "inserted"
    conn.execute("UPDATE source_documents SET status='classified', first_seen_at='2026-11-01T00:00:00'")
    row2 = dict(row, status="pending_classify", first_seen_at="2026-11-19T00:00:00")
    assert db.upsert_document(conn, row2) == "exists"
    r = conn.execute("SELECT status, first_seen_at FROM source_documents WHERE doc_hash='h1'").fetchone()
    assert r["status"] == "classified" and r["first_seen_at"] == "2026-11-01T00:00:00"
    conn.close()


def test_record_batch_conflict_raises_instead_of_overwrite(tmp_path):
    """同一 batch_id 第二次写必须报错，不能静默覆盖上一批统计。"""
    import sqlite3
    import pytest
    conn = db.connect(tmp_path / "kb.sqlite")
    kw = dict(batch_id="b1", created_at="t", root="r", mode="full",
              added=1, duplicated=0, moved=0, quarantined=0, ignored=0, note="")
    db.record_batch(conn, **kw)
    with pytest.raises(sqlite3.IntegrityError):
        db.record_batch(conn, **dict(kw, added=99))
    conn.close()


def test_backup_db_includes_uncheckpointed_wal(tmp_path):
    """backup API 必须带上 WAL 里已提交未 checkpoint 的数据（copy2 会漏）。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    conn.execute("INSERT INTO source_documents(doc_hash, sha256, file_name, src_path, "
                 "batch_id, first_seen_at, last_seen_at, status, dir_path) "
                 "VALUES ('h1','s','a.pdf','/a.pdf','b','t','t','pending_classify','')")
    conn.commit()
    backup = db.backup_db(tmp_path / "kb.sqlite", tmp_path / "backups", keep=2)
    b = db.connect(backup, create=False)
    assert b.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0] == 1
    b.close()
    conn.close()


def test_backup_db_retention_prefers_filename_timestamp(tmp_path):
    """保留策略按文件名时间戳：还原/touch 改掉 mtime 后排序也不能漂（2026-12-19 复核 P3）。"""
    import os
    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    bdir = tmp_path / "backups"
    bdir.mkdir()
    old = bdir / "kb-20261216-000001-000000.db"
    old.write_bytes(b"old")
    mid = bdir / "kb-20261216-120000-000000.db"
    mid.write_bytes(b"mid")
    latest = bdir / "kb-20261216-235959-000000.db"
    latest.write_bytes(b"new")
    base = 1_700_000_000
    # mtime 故意反转：最早的 old 反被 touch 成最新，验证不会把 latest 挤掉
    os.utime(old, (base + 200, base + 200))
    os.utime(mid, (base + 100, base + 100))
    os.utime(latest, (base, base))
    fresh = db.backup_db(src, bdir, keep=2)
    names = {p.name for p in bdir.iterdir() if p.is_file()}
    assert names == {fresh.name, latest.name}
    assert not old.exists() and not mid.exists()


def test_backup_db_layered_retention_and_pinned_labels(tmp_path):
    """每日/每周各留最新一份；带 pinned 标签的永久快照不参与自动清理。"""
    import os
    from datetime import datetime, timedelta

    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    bdir = tmp_path / "backups"
    bdir.mkdir()
    now = datetime.now()

    def put(days_ago, hms, suffix=""):
        d = (now - timedelta(days=days_ago)).strftime("%Y%m%d")
        p = bdir / f"kb-{d}-{hms}-000000{suffix}.db"
        p.write_bytes(b"x")
        # 误导性 mtime：证明分层只看文件名时间戳
        ts = (now - timedelta(days=1 if days_ago else 99)).timestamp()
        os.utime(p, (ts, ts))
        return p

    # 昨天两份：每日层只保护较新的那份，较早那份由每日层清理
    daily_old = put(1, "010101")
    daily_new = put(1, "020202")
    # 20 天前：不在每日窗口，但落在近 8 周窗口内，应被每周层保留
    weekly_keep = put(20, "030303")
    # 70 天前且无标签：超出每日/每周窗口，应被清理
    too_old = put(70, "040404")
    pinned = put(400, "000000", "-pinned-manual")

    fresh = db.backup_db(src, bdir, keep=1)
    names = {p.name for p in bdir.iterdir() if p.is_file()}
    assert fresh.name in names and pinned.name in names
    assert daily_new.name in names and weekly_keep.name in names
    assert daily_old.name not in names and too_old.name not in names

    # label 参数生成 pinned 永久快照
    labeled = db.backup_db(src, bdir, keep=1, label="pre purge")
    assert "-pinned-pre_purge" in labeled.name
    assert labeled.is_file()


def test_backup_db_mirrors_to_offsite_dir(tmp_path, monkeypatch):
    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    mirror = tmp_path / "cloud"
    monkeypatch.setenv("KB_BACKUP_MIRROR_DIR", str(mirror))
    backup = db.backup_db(src, tmp_path / "backups", keep=1)
    target = mirror / backup.name
    assert backup.is_file() and target.is_file()
    assert target.read_bytes() == backup.read_bytes()
    assert not list(mirror.glob("*.tmp*"))          # 原子写：不留半成品


def test_backup_db_mirror_failure_blocks_by_default(tmp_path, monkeypatch):
    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    mirror = tmp_path / "cloud"
    monkeypatch.setenv("KB_BACKUP_MIRROR_DIR", str(mirror))

    def boom(_src, dst):
        from pathlib import Path as _P
        _P(dst).write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(db.shutil, "copy2", boom)
    with pytest.raises(RuntimeError, match="异机备份复制失败"):
        db.backup_db(src, tmp_path / "backups", keep=1)
    assert not list(mirror.glob("*.db"))            # 残缺镜像不会被当成有效备份
    assert not list(mirror.glob("*.tmp*"))


def test_backup_db_mirror_warn_mode_continues(tmp_path, monkeypatch, capsys):
    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    mirror = tmp_path / "cloud"
    monkeypatch.setenv("KB_BACKUP_MIRROR_DIR", str(mirror))
    monkeypatch.setenv("KB_BACKUP_MIRROR_MODE", "warn")
    monkeypatch.setattr(db.shutil, "copy2",
                        lambda _s, _d: (_ for _ in ()).throw(OSError("offline")))
    backup = db.backup_db(src, tmp_path / "backups", keep=1)
    assert backup.is_file()
    assert "异机备份复制失败" in capsys.readouterr().err


def test_backup_db_mirror_dir_also_retains_layered(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    mirror = tmp_path / "cloud"
    mirror.mkdir()
    old_day = (datetime.now() - timedelta(days=70)).strftime("%Y%m%d")
    old_file = mirror / f"kb-{old_day}-010101-000000.db"
    old_file.write_bytes(b"old")
    pinned = mirror / "kb-20200101-000000-000000-pinned-manual.db"
    pinned.write_bytes(b"pin")
    monkeypatch.setenv("KB_BACKUP_MIRROR_DIR", str(mirror))
    backup = db.backup_db(src, tmp_path / "backups", keep=1)
    assert (mirror / backup.name).is_file()
    assert pinned.is_file()                         # pinned 永远保留
    assert not old_file.exists()                    # 超窗口旧镜像被清理


def test_backup_db_cleans_crash_leftover_tmp_files(tmp_path, monkeypatch):
    """崩溃残留的本地 .db.tmp-* 与镜像 .db.tmp-* 要在下次备份时回收，且成功后不留临时文件。"""
    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    bdir = tmp_path / "backups"
    bdir.mkdir()
    mirror = tmp_path / "cloud"
    mirror.mkdir()
    stale_local = bdir / ".kb-20260101-000000-000000.db.tmp-99999"
    stale_mirror = mirror / "kb-20260101-000000-000000.db.tmp-99999"
    fresh_local = bdir / ".kb-20260101-000000-000001.db.tmp-88888"
    fresh_mirror = mirror / "kb-20260101-000000-000001.db.tmp-88888"
    for p in (stale_local, stale_mirror, fresh_local, fresh_mirror):
        p.write_bytes(b"partial")
    old = time.time() - db.STALE_TMP_AGE_SEC - 60
    os.utime(stale_local, (old, old))
    os.utime(stale_mirror, (old, old))
    monkeypatch.setenv("KB_BACKUP_MIRROR_DIR", str(mirror))
    backup = db.backup_db(src, bdir, keep=1)
    assert backup.is_file()
    assert not stale_local.exists() and not stale_mirror.exists()
    # 龄期未到的临时文件可能属于并发备份，必须保留
    assert fresh_local.exists() and fresh_mirror.exists()
    assert sorted(p.name for p in bdir.glob(".*.db.tmp-*")) == [fresh_local.name]
    assert sorted(p.name for p in mirror.glob("*.db.tmp-*")) == [fresh_mirror.name]


def test_fresh_and_upgraded_schema_identical(tmp_path):
    """全新库 vs 从 001~008 增量升级的库，sqlite_master 必须完全一致。"""
    import sqlite3
    fresh = db.connect(tmp_path / "fresh.sqlite")
    legacy_path = tmp_path / "legacy.sqlite"
    raw = sqlite3.connect(str(legacy_path))
    raw.row_factory = sqlite3.Row
    raw.execute("CREATE TABLE schema_version (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    for version, fn in db.MIGRATIONS[:8]:
        fn(raw)
        raw.execute("INSERT INTO schema_version VALUES (?, 't')", (version,))
    raw.commit()
    raw.close()
    upgraded = db.connect(legacy_path)

    sql = ("SELECT type, name, sql FROM sqlite_master "
           "WHERE name NOT LIKE 'sqlite_%' AND name != 'schema_version' "
           "ORDER BY type, name")
    assert fresh.execute(sql).fetchall() == upgraded.execute(sql).fetchall()
    fresh.close()
    upgraded.close()


def test_009_partial_state_is_completed(tmp_path):
    """009 中途失败留下的半完成状态（只加了 review_state）能被补齐。"""
    import sqlite3
    p = tmp_path / "legacy.sqlite"
    raw = sqlite3.connect(str(p))
    raw.row_factory = sqlite3.Row
    raw.execute("CREATE TABLE schema_version (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    for version, fn in db.MIGRATIONS[:8]:
        fn(raw)
        raw.execute("INSERT INTO schema_version VALUES (?, 't')", (version,))
    raw.execute("ALTER TABLE labels_staging ADD COLUMN review_state TEXT")  # 第一条 ALTER 成功
    raw.commit()
    raw.close()
    conn = db.connect(p)
    assert {"review_state", "review_model", "review_note"} <= _cols(conn, "labels_staging")
    conn.close()


# ---------------- T14：迁移事务化 + 并发保护 ----------------
def test_023_question_freq_n_docs_equals_distinct_docs(tmp_path):
    """L9：016 唯一索引后 `n_docs` 与 `n_distinct_docs` 必然相等，视图里直接统一，
    别让报表拿两者做差/做比误读成"同文档内有重复题"。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name='question_freq'").fetchone()[0]
    assert "COUNT(DISTINCT q.doc_hash) AS n_docs" in sql
    conn.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, src_path, dir_path, status,"
        " collection, batch_id, first_seen_at, last_seen_at) VALUES"
        " ('d1','s1','a.md','/a.md','A','processed','课A','b','t','t'),"
        " ('d2','s2','b.md','/b.md','B','processed','课B','b','t','t')")
    for i, dh in enumerate(("d1", "d2"), start=1):
        conn.execute(
            "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, qtype,"
            " conf, q_norm, q_norm_hash, simhash, q_key, answer_state, extracted_at)"
            " VALUES (?,1,'什么是 Redis 持久化？','答案',0,1,'八股','high','n','h',0,?, 'ok','t')",
            (dh, f"{dh}:h"))
    conn.commit()
    row = conn.execute(
        "SELECT n_docs, n_distinct_docs, n_distinct_collections FROM question_freq").fetchone()
    assert tuple(row) == (2, 2, 2)
    conn.close()


def test_022_cd_qkey_index_exists(tmp_path):
    """M10 + 2026-12-16 #14：canonical_dependents 改为 question_variants 视图，
    按 q_key 反查仍走 question_variants.idx_var_qkey 索引。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    kind = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='canonical_dependents'").fetchone()[0]
    assert kind == "view"
    indexes = {r["name"] for r in conn.execute(
        "PRAGMA index_list(question_variants)").fetchall()}
    assert "idx_var_qkey" in indexes
    plan = conn.execute(
        "EXPLAIN QUERY PLAN SELECT q_key, canonical_id FROM canonical_dependents "
        "WHERE q_key IN ('a','b')").fetchall()
    assert any("idx_var_qkey" in str(tuple(r)) for r in plan)
    conn.close()


def test_010_batches_state_column(tmp_path):
    conn = db.connect(tmp_path / "kb.sqlite")
    assert {"state", "updated_at"} <= _cols(conn, "batches")
    db.record_batch(conn, batch_id="b1", created_at="t", root="r", mode="full")
    assert db.batch_state(conn, "b1") == db.BATCH_COMPLETED      # 老口径默认已完成
    db.start_batch(conn, batch_id="b2", root="r", mode="full")
    assert db.batch_state(conn, "b2") == db.BATCH_RUNNING
    db.update_batch(conn, "b2", state=db.BATCH_FAILED, added=3, note="boom")
    row = conn.execute("SELECT state, added, note FROM batches WHERE batch_id='b2'").fetchone()
    assert tuple(row) == (db.BATCH_FAILED, 3, "boom")
    conn.close()


def test_011_document_events_backfilled_from_note(tmp_path):
    """老库的 note 在 011 迁移时一次性搬进事件表（旧行可迁移）。"""
    import sqlite3
    p = tmp_path / "legacy.sqlite"
    raw = sqlite3.connect(str(p))
    raw.row_factory = sqlite3.Row
    raw.execute("CREATE TABLE schema_version (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    for version, fn in db.MIGRATIONS[:10]:                 # 只到 010，模拟老库
        fn(raw)
        raw.execute("INSERT INTO schema_version VALUES (?, 't')", (version,))
    raw.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, src_path, dir_path, status, "
        "batch_id, first_seen_at, last_seen_at, note) "
        "VALUES ('h1','s','a.doc','/a.doc','A','superseded','b','t','t',"
        " 'converted_to:A/a.docx#deadbeefdeadbeef')")
    raw.commit()
    raw.close()

    conn = db.connect(p)                                   # 011 在这里跑
    assert "011_document_events" in db.applied_versions(conn)
    rows = conn.execute("SELECT kind, payload FROM document_events").fetchall()
    assert [r["kind"] for r in rows] == ["converted_to"]
    assert '"name":"a.docx"' in rows[0]["payload"]
    conn.close()


def test_each_migration_is_its_own_transaction(tmp_path):
    """迁移中途失败：该版本回滚干净（不留半列），且不被记成已应用，可续跑。"""
    import pytest
    conn = db.connect(tmp_path / "kb.sqlite")
    applied_before = db.applied_versions(conn)

    def boom(c):
        c.execute("ALTER TABLE labels_staging ADD COLUMN half_done TEXT")
        raise RuntimeError("注入失败")

    with pytest.raises(RuntimeError):
        db._apply_one(conn, "012_injected", boom)
    assert "half_done" not in _cols(conn, "labels_staging")
    assert db.applied_versions(conn) == applied_before

    def ok(c):
        c.execute("ALTER TABLE labels_staging ADD COLUMN half_done TEXT")

    assert db._apply_one(conn, "012_injected", ok) == "applied"
    assert "half_done" in _cols(conn, "labels_staging")
    assert db._apply_one(conn, "012_injected", ok) == "already"   # 锁内二次校验
    conn.close()


def test_concurrent_migrate_is_safe(tmp_path):
    """两个进程同时 migrate：版本只记一次，后到者走"已应用"分支，不重放 DDL。"""
    import threading
    p = tmp_path / "kb.sqlite"
    db.connect(p).close()                     # 先建好库
    conn = db.connect(p, create=False)
    conn.execute("DELETE FROM schema_version")   # 清空版本表：模拟多进程同时首连
    conn.commit()
    conn.close()

    errors: list[BaseException] = []

    def run():
        try:
            c = db.connect(p, create=False)
            db.migrate(c)
            c.close()
        except BaseException as ex:            # noqa: BLE001
            errors.append(ex)

    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    conn = db.connect(p, create=False)
    versions = db.applied_versions(conn)
    assert versions == [v for v, _fn in db.MIGRATIONS]
    # 版本表没有重复行（INSERT 报冲突而不是 OR REPLACE 掩盖）
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == len(db.MIGRATIONS)
    conn.close()


def test_split_sql_ignores_comments_and_quotes():
    stmts = db.split_sql("-- a; b\nCREATE TABLE t(x TEXT); INSERT INTO t VALUES ('a;b'); /* x;y */")
    assert stmts == ["CREATE TABLE t(x TEXT)", "INSERT INTO t VALUES ('a;b')"]


def test_migrate_does_not_replay_applied_versions(tmp_path):
    conn = db.connect(tmp_path / "kb.sqlite")
    calls = []
    for version, fn in db.MIGRATIONS[:2]:
        calls.append(version)
    before = conn.execute("SELECT applied_at FROM schema_version WHERE version='001_init'").fetchone()
    db.migrate(conn)
    active = conn.in_transaction                 # 迁移结束后不留悬挂事务
    after = conn.execute("SELECT applied_at FROM schema_version WHERE version='001_init'").fetchone()
    assert before["applied_at"] == after["applied_at"]
    assert active is False and calls == ["001_init", "002_parent_dir"]
    conn.close()


def test_begin_immediate_refuses_to_commit_caller_transaction(tmp_path):
    """迁移事务辅助函数不得静默提交调用方尚未提交的业务事务。"""
    import pytest

    conn = db.connect(tmp_path / "kb.sqlite")
    conn.execute(
        "INSERT INTO document_products (doc_hash, text_source, questions_n, updated_at) "
        "VALUES ('pending-tx', 'md', 3, 'now')")
    assert conn.in_transaction

    with pytest.raises(RuntimeError, match="active transaction"):
        db._begin_immediate(conn)

    # 拒绝调用不应提交或回滚调用方的事务；由调用方显式处理。
    assert conn.in_transaction
    assert conn.execute(
        "SELECT questions_n FROM document_products WHERE doc_hash='pending-tx'"
    ).fetchone()[0] == 3
    conn.rollback()
    assert conn.execute(
        "SELECT COUNT(*) FROM document_products WHERE doc_hash='pending-tx'"
    ).fetchone()[0] == 0
    conn.close()


# ---------------- 2026-12-10 评审 M8/M9：迁移指纹 + 只在缺版本时进锁 ----------------

def test_applied_migration_records_checksum(tmp_path):
    """M9：新应用的迁移必须记指纹。"""
    from mianjing_kb.kb import db as kbdb
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    try:
        row = conn.execute("SELECT checksum FROM schema_version WHERE version='001_init'"
                           ).fetchone()
        assert row and row[0] and len(row[0]) == 16
    finally:
        conn.close()


def test_changed_migration_body_without_version_bump_is_rejected(tmp_path, monkeypatch):
    """M9：改了已发布迁移的函数体却没升版本号 → 下次开库直接报错（不许静默分叉）。"""
    from mianjing_kb.kb import db as kbdb
    db_path = tmp_path / "kb.sqlite"
    kbdb.connect(db_path).close()

    def tampered(conn):                    # 同名不同体
        conn.execute("CREATE TABLE IF NOT EXISTS _tamper_probe(x)")

    monkeypatch.setattr(kbdb, "MIGRATIONS",
                        [("001_init", tampered)] + list(kbdb.MIGRATIONS[1:]))
    with pytest.raises(RuntimeError, match="迁移体已变更"):
        kbdb.connect(db_path)


def test_reopen_does_not_take_write_lock_for_applied_migrations(tmp_path, monkeypatch):
    """M8：全部已应用时不再逐个 BEGIN IMMEDIATE。"""
    from mianjing_kb.kb import db as kbdb
    db_path = tmp_path / "kb.sqlite"
    kbdb.connect(db_path).close()
    calls = {"n": 0}
    real = kbdb._begin_immediate

    def counting(conn, retries=kbdb.BEGIN_RETRIES):
        calls["n"] += 1
        return real(conn, retries)

    monkeypatch.setattr(kbdb, "_begin_immediate", counting)
    kbdb.connect(db_path).close()
    assert calls["n"] == 0


def test_migration_033_audit_chain_backfills_and_alters_legacy_tables(tmp_path):
    """033：q_reject_log 补 q_key/q_text 并按现存题回填；golden_labels_history 补人工确认列；
    历史归档表 question_noise 存在时补 030/031 三列。"""
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    # 退回 033 之前的表结构
    conn.execute("DELETE FROM schema_version WHERE version='033_audit_chain'")
    conn.execute("DROP TABLE q_reject_log")
    conn.execute(
        "CREATE TABLE q_reject_log (qid INTEGER NOT NULL, reason TEXT NOT NULL, "
        "source TEXT NOT NULL DEFAULT 'manual', created_at TEXT NOT NULL, "
        "PRIMARY KEY (qid, created_at))")
    conn.execute("DROP TABLE golden_labels_history")
    conn.execute(
        "CREATE TABLE golden_labels_history (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "q_norm_hash TEXT NOT NULL, q_text TEXT, topic_gold TEXT, qtype_gold TEXT, "
        "difficulty_gold INTEGER, annotator TEXT, created_at TEXT, sample_source TEXT, "
        "verdict TEXT, blind INTEGER, replaced_at TEXT NOT NULL, replaced_by TEXT, "
        "reason TEXT, topic_verdict TEXT, qtype_verdict TEXT, difficulty_verdict TEXT)")
    conn.execute("CREATE TABLE question_noise (qid INTEGER PRIMARY KEY, q_text TEXT, a_text TEXT)")
    conn.execute(
        "INSERT INTO questions(doc_hash, seq, q_text, a_text, span_start, span_end, q_norm, "
        "q_norm_hash, simhash, extracted_at, q_key) VALUES ('d',1,'什么是 A？','答案',0,1,"
        "'什么是a','hashA',0,'now','d:hashA')")
    qid = conn.execute("SELECT qid FROM questions").fetchone()[0]
    conn.execute("INSERT INTO q_reject_log (qid, reason, source, created_at) VALUES (?,?,?,?)",
                 (qid, "理由", "manual", "t"))
    conn.commit()

    db.migrate(conn)
    assert {"q_key", "q_text"} <= _cols(conn, "q_reject_log")
    log = conn.execute("SELECT q_key, q_text FROM q_reject_log WHERE qid=?", (qid,)).fetchone()
    assert (log["q_key"], log["q_text"]) == ("d:hashA", "什么是 A？")
    assert {"human_confirmed_at", "human_confirmer"} <= _cols(conn, "golden_labels_history")
    assert {"answer_confirmed_at", "answer_confirmer", "source_batch"} <= _cols(conn, "question_noise")
    conn.close()


def test_backup_db_mirror_warn_when_mirror_dir_uncreatable(tmp_path, monkeypatch, capsys):
    """review 修复：warn 模式下镜像目录本身不可创建（如盘符离线/路径被占）也应只告警。"""
    src = tmp_path / "kb.sqlite"
    conn = db.connect(src)
    conn.close()
    blocked = tmp_path / "not_a_dir"
    blocked.write_text("x", encoding="utf-8")     # 已有普通文件，mkdir 会 OSError
    monkeypatch.setenv("KB_BACKUP_MIRROR_DIR", str(blocked))
    monkeypatch.setenv("KB_BACKUP_MIRROR_MODE", "warn")
    backup = db.backup_db(src, tmp_path / "backups", keep=1)
    assert backup.is_file()
    assert "异机备份复制失败" in capsys.readouterr().err


# ---------- 2026-12-22 第三批：.sql 载荷指纹 ----------

def _schema_copy_with_edit(tmp_path, name: str, old: str, new: str):
    """把 meta/schema 复制到临时目录并改一处，返回新的 SCHEMA_FILE（模拟"改了已发布 DDL"）。"""
    import shutil
    dst = tmp_path / "schema"
    shutil.copytree(db.SCHEMA_FILE.parent, dst)
    p = dst / name
    text = p.read_text(encoding="utf-8")
    assert old in text
    p.write_text(text.replace(old, new, 1), encoding="utf-8")
    return dst / "001_init.sql"


def test_payload_checksum_recorded_for_sql_migrations(tmp_path):
    """001/004/005/007/008 的 DDL 来自 meta/schema/*.sql，必须与函数体指纹一起记账。"""
    conn = db.connect(tmp_path / "kb.sqlite")
    rows = dict(conn.execute("SELECT version, payload_checksum FROM schema_version").fetchall())
    conn.close()
    for version in db.MIGRATION_PAYLOADS:
        assert rows[version], f"{version} 必须记 .sql 载荷指纹"
    assert rows["003_source_spans"] is None      # 纯 ALTER 迁移体，没有 .sql 载荷
    assert rows["006_questions_topic"] is None


def test_payload_drift_blocks_open(tmp_path, monkeypatch):
    """改了已发布迁移的 .sql 载荷而不升版本号 → 开库必须报错（老库不会重跑，会静默分叉）。"""
    path = tmp_path / "kb.sqlite"
    db.connect(path).close()
    monkeypatch.setattr(db, "SCHEMA_FILE",
                        _schema_copy_with_edit(tmp_path, "004_questions.sql", "q_text", "q_text_x"))
    monkeypatch.delenv(db.ALLOW_PAYLOAD_DRIFT_ENV, raising=False)
    with pytest.raises(RuntimeError, match=r"\.sql 载荷已变更"):
        db.connect(path)


def test_payload_drift_can_be_allowed_explicitly(tmp_path, monkeypatch, capsys):
    """显式放行只降级成告警（确知库结构与新 DDL 一致时用）。"""
    path = tmp_path / "kb.sqlite"
    db.connect(path).close()
    monkeypatch.setattr(db, "SCHEMA_FILE",
                        _schema_copy_with_edit(tmp_path, "004_questions.sql", "q_text", "q_text_x"))
    monkeypatch.setenv(db.ALLOW_PAYLOAD_DRIFT_ENV, "1")
    db.connect(path).close()          # 不抛
    assert "已按 KB_ALLOW_PAYLOAD_DRIFT=1 放行" in capsys.readouterr().err


def test_legacy_rows_get_payload_backfill_with_warning(tmp_path, capsys):
    """历史行（payload_checksum 为 NULL）首次开库补记指纹，并明说"补记前的漂移无法追溯"。"""
    path = tmp_path / "kb.sqlite"
    conn = db.connect(path)
    conn.execute("UPDATE schema_version SET payload_checksum=NULL")
    conn.commit()
    conn.close()

    db.connect(path).close()          # 触发补记
    err = capsys.readouterr().err
    assert "补记 .sql 载荷指纹" in err and "无法追溯" in err

    conn = db.connect(path, create=False, readonly=True)
    rows = dict(conn.execute("SELECT version, payload_checksum FROM schema_version").fetchall())
    conn.close()
    assert all(rows[v] for v in db.MIGRATION_PAYLOADS)
