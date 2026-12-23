# -*- coding: utf-8 -*-
"""retire_questions：按 doc_hash 退役题目，连带 FTS / 向量 / canonical 依赖。"""
import json
import sqlite3
from pathlib import Path

import pytest
from mianjing_kb import retire_questions as rq
from mianjing_kb.kb import config


@pytest.fixture()
def db(tmp_path, monkeypatch):
    p = tmp_path / "kb.sqlite"
    con = sqlite3.connect(p)
    con.executescript(
        """
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, q_norm_hash TEXT, q_key TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
CREATE TABLE canonical_questions(canonical_id TEXT PRIMARY KEY, title_norm TEXT);
CREATE TABLE canonical_dependents(canonical_id TEXT, q_key TEXT, doc_hash TEXT, collection TEXT);
CREATE TABLE question_variants(variant_id INTEGER, canonical_id TEXT, doc_hash TEXT, q_key TEXT);
CREATE TABLE label_facts(q_norm_hash TEXT, topic TEXT);
""")
    con.executemany("INSERT INTO questions VALUES(?,?,?,?,?)", [
        (1, "gone", "旧题一", "h1", "gone:h1"),
        (2, "gone", "旧题二", "h2", "gone:h2"),
        (3, "keep", "留存题", "h3", "keep:h3")])
    con.executemany("INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(?,?,?)", [
        (1, "旧题一", "a"), (2, "旧题二", "a"), (3, "留存题", "a")])
    con.executemany("INSERT INTO canonical_questions(canonical_id, title_norm) VALUES(?,?)", [
        ("c1", "c"), ("c2", "c")])
    con.executemany("INSERT INTO canonical_dependents VALUES(?,?,?,?)", [
        ("c1", "gone:h1", "gone", ""), ("c1", "gone:h2", "gone", ""),
        ("c2", "keep:h3", "keep", "")])
    con.executemany("INSERT INTO question_variants VALUES(?,?,?,?)", [
        (1, "c1", "gone", "gone:h1"), (2, "c2", "keep", "keep:h3")])
    con.execute("INSERT INTO label_facts VALUES('h1','并发')")
    con.commit(); con.close()
    monkeypatch.setattr(config, "BUILD_DIR", tmp_path)
    return p


def test_dry_run_reports_without_deleting(db):
    con = sqlite3.connect(db)
    res = rq.retire(con, ["gone"], apply=False)
    assert res["questions"] == 2 and res["applied"] is False
    assert res["tables"]["questions_fts"] == 2
    assert res["tables"]["canonical_dependents"] == 2
    assert res["label_facts_touched"] == 1
    assert con.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 3
    con.close()


def test_apply_removes_rows_and_prunes_empty_canonical(db):
    con = sqlite3.connect(db)
    res = rq.retire(con, ["gone"], apply=True)
    assert res["applied"] is True and res["canonical_questions_removed"] == 1
    assert con.execute("SELECT qid FROM questions ORDER BY qid").fetchall() == [(3,)]
    assert con.execute("SELECT rowid FROM questions_fts ORDER BY rowid").fetchall() == [(3,)]
    assert con.execute("SELECT canonical_id FROM canonical_questions").fetchall() == [("c2",)]
    assert con.execute("SELECT canonical_id FROM canonical_dependents").fetchall() == [("c2",)]
    assert con.execute("SELECT canonical_id FROM question_variants").fetchall() == [("c2",)]
    assert con.execute("SELECT COUNT(*) FROM label_facts").fetchone()[0] == 1   # 词级事实不动
    con.close()


def test_apply_removes_external_content_fts_entries(tmp_path, monkeypatch):
    """P2-1：external content 的 questions_fts 必须在删 questions 之前删索引，否则残留行。"""
    p = tmp_path / "kb.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       q_norm_hash TEXT, q_key TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram',
  content='questions', content_rowid='qid');
""")
    con.executemany("INSERT INTO questions VALUES(?,?,?,?,?,?)", [
        (1, "gone", "旧题一", "a", "h1", "gone:h1"),
        (2, "keep", "留存题", "a", "h3", "keep:h3")])
    con.executemany("INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(?,?,?)", [
        (1, "旧题一", "a"), (2, "留存题", "a")])
    con.commit()
    monkeypatch.setattr(config, "BUILD_DIR", tmp_path)
    res = rq.retire(con, ["gone"], apply=True)
    assert res["tables"]["questions_fts"] == 1
    assert [r[0] for r in con.execute("SELECT id FROM questions_fts_docsize ORDER BY id")] == [2]
    assert con.execute(
        "SELECT rowid FROM questions_fts WHERE questions_fts MATCH '\"旧题一\"'").fetchall() == []
    con.execute("INSERT INTO questions_fts(questions_fts) VALUES('integrity-check')")
    con.close()


def test_main_rejects_missing_db(tmp_path):
    assert rq.main(["--db", str(tmp_path / "missing.sqlite"), "--doc-hash", "x"]) == 2
    assert not (tmp_path / "missing.sqlite").exists()


def test_apply_scopes_canonical_cleanup_candidates_and_witnesses(tmp_path):
    path = tmp_path / "kb.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_key TEXT);
        CREATE TABLE canonical_questions(canonical_id TEXT PRIMARY KEY, witness INTEGER, updated_at TEXT);
        CREATE TABLE canonical_dependents(canonical_id TEXT, q_key TEXT, doc_hash TEXT, collection TEXT);
        CREATE TABLE question_variants(canonical_id TEXT, q_key TEXT, doc_hash TEXT);
        CREATE TABLE merge_candidates(q_key TEXT PRIMARY KEY, canonical_id TEXT, status TEXT);
        INSERT INTO questions VALUES(1,'gone','gone:h1'),(2,'gone','gone:h2'),(3,'keep','keep:h3');
        INSERT INTO canonical_questions VALUES('affected',2,'old'),('survivor',2,'old'),('unrelated-orphan',9,'old');
        INSERT INTO canonical_dependents VALUES
          ('affected','gone:h1','gone','c1'),('survivor','gone:h2','gone','c1'),
          ('survivor','keep:h3','keep','c2');
        INSERT INTO question_variants VALUES
          ('affected','gone:h1','gone'),('survivor','gone:h2','gone'),('survivor','keep:h3','keep');
        INSERT INTO merge_candidates VALUES
          ('gone:h1','affected','pending'),('keep:h3','survivor','approved'),
          ('other:h9','unrelated-orphan','rejected');
        """)
    con.commit()
    con.close()

    con = sqlite3.connect(path)
    res = rq.retire(con, ["gone"], apply=True)
    con.commit()
    con.close()
    assert res["canonical_questions_removed"] == 1
    assert res["merge_candidates_removed"] == 1
    con = sqlite3.connect(path)
    assert con.execute("SELECT canonical_id FROM canonical_questions ORDER BY 1").fetchall() == [
        ("survivor",), ("unrelated-orphan",)]
    assert con.execute("SELECT witness FROM canonical_questions WHERE canonical_id='survivor'"
                       ).fetchone()[0] == 1
    assert con.execute("SELECT q_key,status FROM merge_candidates ORDER BY 1").fetchall() == [
        ("keep:h3", "approved"), ("other:h9", "rejected")]
    con.close()


def test_main_preview_skips_lock_and_apply_uses_target_parent(tmp_path, monkeypatch, capsys):
    configured = tmp_path / "configured"
    configured.mkdir()
    monkeypatch.setattr(config, "BUILD_DIR", configured)
    target = tmp_path / "custom" / "online.db"
    target.parent.mkdir()
    con = sqlite3.connect(target)
    con.execute("CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_key TEXT)")
    con.execute("INSERT INTO questions VALUES(1,'gone','gone:h1')")
    con.commit()
    con.close()
    calls = []
    backup_seen = []
    real_lock = rq.wlock.write_lock
    real_backup = rq.kbdb.backup_db

    def checked(*args, **kwargs):
        calls.append((args, kwargs))
        return real_lock(*args, **kwargs)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("预览不应拿写锁或做备份")

    def checked_backup(db_path, *args, **kwargs):
        locked, holder = rq.wlock.inspect_lock(target.parent / "locks" / "kb.lock")
        backup_seen.append((locked, (holder or {}).get("tool")))
        return real_backup(db_path, *args, **kwargs)

    monkeypatch.setattr(rq.wlock, "write_lock", checked)
    monkeypatch.setattr(rq.kbdb, "backup_db", forbidden)
    assert rq.main(["--db", str(target), "--doc-hash", "gone"]) == 0
    capsys.readouterr()
    assert calls == [] and backup_seen == []
    monkeypatch.setattr(rq.kbdb, "backup_db", checked_backup)
    assert rq.main(["--db", str(target), "--doc-hash", "gone", "--apply"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(calls) == 1
    assert calls[0][1]["build_dir"] == target.parent
    assert calls[0][1]["target"] == target
    assert backup_seen == [(True, "retire_questions")]
    assert Path(out["backup"]).is_file()
    assert not (configured / "locks").exists()
    assert (target.parent / "locks" / "kb.lock").exists()


# ---------- 第六轮审查回归（候选 R6-13/18） ----------

def test_retire_vec_delete_failure_aborts(tmp_path):
    """R6-13：vec0 虚表 DELETE 在扩展未加载时必抛 OperationalError——旧代码 pass 吞掉
    却报 applied=True，留孤儿向量还谎报删除成功（refresh.copy_vec 的 orphan 检查会拒拷）。
    修复后删除失败必须中止，事务整体回滚。"""
    path = tmp_path / "kb.db"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_key TEXT);"
        "INSERT INTO questions VALUES(1,'gone','g:1'),(2,'keep','k:2');"
        # 用无 INSTEAD OF 触发器的视图模拟 vec0 虚表：DELETE 必抛 OperationalError
        "CREATE VIEW vec_questions AS SELECT 1 AS rowid;")
    con.commit()
    with pytest.raises(RuntimeError, match="vec_questions"):
        rq.retire(con, ["gone"], apply=True)
    left = [r[0] for r in con.execute("SELECT qid FROM questions")]
    assert left == [1, 2]          # 中止即回滚，不得半删
    con.close()


def test_main_apply_opens_conn_with_vec_loader(tmp_path, monkeypatch):
    """R6-13：写路径必须仿 refresh.py 先加载 sqlite-vec，否则删除永远静默失败。"""
    import sys as _sys
    import types
    loaded = []
    fake = types.SimpleNamespace(load=lambda c: loaded.append(c))
    monkeypatch.setitem(_sys.modules, "sqlite_vec", fake)
    calls = []

    class FakeConn:
        def enable_load_extension(self, flag):
            calls.append(("ext", flag))

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr(rq.sqlite3, "connect", lambda _s: FakeConn())
    conn = rq._open_write(tmp_path / "kb.db")
    assert len(loaded) == 1                      # sqlite_vec.load 被调用
    assert ("ext", True) in calls and ("ext", False) in calls
    conn.close()


def test_retire_recomputes_topic_after_member_removed(tmp_path):
    """R6-18：退役整源后簇上不得残留已消失成员的旧主题——统一走
    canonical.recompute_canonical（topic 多数票 + witness），而非只修 witness。"""
    from mianjing_kb.kb import db as kbdb
    path = tmp_path / "kb.sqlite"
    conn = kbdb.connect(path)
    for h, topic in (("gone", "并发"), ("keep", "Redis")):
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
            "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, topic) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (h, h + "0" * 48, f"{h}.pdf", ".pdf", 1, f"x/{h}.pdf", "02", "classified",
             "t", "now", "now", topic))
    conn.execute(
        "INSERT INTO canonical_questions (canonical_id, title_norm, topic, center_vec, "
        "witness, created_at, updated_at) VALUES ('c1', '持久化', '并发', NULL, 2, 'now', 'now')")
    conn.execute(  # 034 起 canonical_dependents 是 question_variants 的视图，变体即成员口径
        "INSERT INTO question_variants (variant_id, canonical_id, doc_hash, question_no, "
        "answering_text, collection, created_at, q_key) VALUES "
        "('v-gone', 'c1', 'gone', '1', '答', 'c1', 'now', 'gone:h'), "
        "('v-keep', 'c1', 'keep', '1', '答', 'c2', 'now', 'keep:h')")
    conn.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) VALUES "
        "(1, 'gone', 1, '持久化？', '答', '八股', 'high', '持久化', 'gone:h', 0, 0, 1, 'now')")
    conn.commit()
    res = rq.retire(conn, ["gone"], apply=True)
    conn.commit()
    row = conn.execute("SELECT topic, witness FROM canonical_questions WHERE canonical_id='c1'"
                       ).fetchone()
    assert res["applied"] is True
    assert row["witness"] == 1
    assert row["topic"] == "Redis"       # 旧实现：witness 修了，topic 仍残留"并发"
    conn.close()
