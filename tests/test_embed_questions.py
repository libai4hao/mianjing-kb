# -*- coding: utf-8 -*-
"""embed_questions：编码失败必须保住旧向量表，成功才事务替换。"""
import json
import os
import sqlite3
from pathlib import Path

import pytest

sqlite_vec = pytest.importorskip("sqlite_vec")
from mianjing_kb import embed_questions as E  # noqa: E402


def _mk_db(path: Path, rows=((1, "什么是 JVM"), (2, "MySQL 索引"))):
    con = sqlite3.connect(str(path))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.execute(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_text TEXT, topic TEXT, "
        "qtype TEXT, difficulty INTEGER, q_key TEXT, doc_hash TEXT, q_norm_hash TEXT)")
    con.executemany(
        "INSERT INTO questions VALUES(?,?,?,?,?,?,?,?)",
        [(qid, text, "JVM", "八股", 2, f"k{qid}", "d", f"n{qid}") for qid, text in rows])
    E.create_vec_table(con)
    con.execute(
        "INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
        "VALUES (?,?,?,?,?,?)",
        (1, sqlite_vec.serialize_float32([9.0] * E.DIM), "old", "old", 1, "old"))
    E.write_vec_meta(con, "old-hash", model_sha256="test-sha")
    con.commit()
    con.close()


def _mk_plain(path: Path, rows):
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_text TEXT, topic TEXT, "
        "qtype TEXT, difficulty INTEGER, q_key TEXT, doc_hash TEXT, q_norm_hash TEXT)")
    con.executemany(
        "INSERT INTO questions VALUES(?,?,?,?,?,?,?,?)",
        [(qid, text, "JVM", "八股", 2, f"k{qid}", "d", f"n{qid}") for qid, text in rows])
    con.commit()
    con.close()


def _mk_vec_source(path: Path, rows, values: dict[int, float], sha: str = "sha-x"):
    _mk_plain(path, rows)
    con = sqlite3.connect(str(path))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    E.create_vec_table(con)
    for qid, val in values.items():
        con.execute(
            "INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
            "VALUES (?,?,?,?,?,?)",
            (qid, sqlite_vec.serialize_float32([val] * E.DIM), "JVM", "八股", 2, f"k{qid}"))
    E.write_vec_meta(con, "old-hash", model_sha256=sha)
    con.commit()
    con.close()


def _vec_blob(path: Path, qid: int) -> bytes:
    con = sqlite3.connect(str(path))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    try:
        return con.execute(
            "SELECT embedding FROM vec_questions WHERE rowid=?", (qid,)).fetchone()[0]
    finally:
        con.close()


def _count(path: Path) -> int:
    con = sqlite3.connect(str(path))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    try:
        return con.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0]
    finally:
        con.close()


class FakeModel:
    def __init__(self, fail=False):
        self.fail = fail

    def embed(self, texts):
        if self.fail:
            raise RuntimeError("onnx boom")
        return [[0.1] * E.DIM for _ in texts]


def test_model_load_failure_keeps_old_vectors(tmp_path, monkeypatch):
    db = tmp_path / "kb.db"
    _mk_db(db)
    monkeypatch.setattr(E, "get_model", lambda: (_ for _ in ()).throw(RuntimeError("model boom")))
    with pytest.raises(RuntimeError, match="model boom"):
        E.run(db)
    assert _count(db) == 1
    assert not list(tmp_path.glob("*vec-staging*"))   # 失败也要清掉本次标记/旁路


def test_encode_failure_keeps_old_vectors(tmp_path, monkeypatch):
    db = tmp_path / "kb.db"
    _mk_db(db)
    monkeypatch.setattr(E, "get_model", lambda: FakeModel(fail=True))
    with pytest.raises(RuntimeError, match="onnx boom"):
        E.run(db)
    assert _count(db) == 1


def test_success_replaces_vectors_and_writes_meta(tmp_path, monkeypatch):
    db = tmp_path / "kb.db"
    _mk_db(db)
    monkeypatch.setattr(E, "get_model", lambda: FakeModel())
    out = E.run(db, batch=1)
    assert out["vectors"] == 2 and out["questions"] == 2
    con = sqlite3.connect(str(db))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    try:
        assert con.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0] == 2
        assert E.read_vec_meta(con)["question_set_hash"] == out["question_set_hash"]
        assert not con.execute(
            "SELECT COUNT(*) FROM vec_questions WHERE topic='old'").fetchone()[0]
    finally:
        con.close()
    assert not list(tmp_path.glob(f".{db.name}.vec-staging-*"))


def _stale_marker(staging: Path, *, pid: int, process_start=None) -> Path:
    marker = E._staging_marker(staging)
    marker.write_text(json.dumps({"run_id": "old", "pid": pid,
                                  "process_start": process_start,
                                  "state": "ENCODING"}, ensure_ascii=False),
                      encoding="utf-8")
    return marker


def test_cleanup_removes_stale_staging_and_sidecars(tmp_path):
    """D-30：历史 staging + 侧车 + 标记必须一起清掉，不能只清主文件。"""
    db = tmp_path / "kb.db"
    staging = tmp_path / f".{db.name}.vec-staging-old.db"
    staging.write_bytes(b"stale")
    for suffix in ("-wal", "-shm"):
        Path(str(staging) + suffix).write_bytes(b"x")
    marker = _stale_marker(staging, pid=99999999)
    E._cleanup_stale_staging(db)
    assert not staging.exists()
    assert not Path(str(staging) + "-wal").exists()
    assert not Path(str(staging) + "-shm").exists()
    assert not marker.exists()


def test_cleanup_refuses_live_staging(tmp_path):
    """D-30：标记指向仍活着的任务 → 中止新任务，绝不误删。"""
    db = tmp_path / "kb.db"
    staging = tmp_path / f".{db.name}.vec-staging-live.db"
    staging.write_bytes(b"active")
    _stale_marker(staging, pid=os.getpid(),
                  process_start=E._process_start(os.getpid()))
    with pytest.raises(RuntimeError, match="仍在运行"):
        E._cleanup_stale_staging(db)
    assert staging.exists()


def test_cleanup_deletes_pid_reuse_marker(tmp_path):
    """D-30：PID 被复用（创建时间不一致）→ 按残留清理，不误判为活任务。"""
    pytest.importorskip("psutil")
    db = tmp_path / "kb.db"
    staging = tmp_path / f".{db.name}.vec-staging-reuse.db"
    staging.write_bytes(b"stale")
    start = E._process_start(os.getpid())
    _stale_marker(staging, pid=os.getpid(),
                  process_start=(start - 3600 if start else 1))
    E._cleanup_stale_staging(db)
    assert not staging.exists()


def test_cleanup_failure_aborts(tmp_path):
    """D-30：清理失败必须报错中止，不能 pass 吞掉。"""
    db = tmp_path / "kb.db"
    staging = tmp_path / f".{db.name}.vec-staging-stuck.db"
    staging.mkdir()                         # 目录无法 unlink → 天然触发 OSError
    _stale_marker(staging, pid=99999999)
    with pytest.raises(RuntimeError, match="清理失败"):
        E._cleanup_stale_staging(db)
    assert staging.exists()


def test_run_sorts_by_length_before_batching(tmp_path, monkeypatch):
    """P0-1：长题不能排在短题批次里把整批 padding 拖到 512 token。"""
    db = tmp_path / "kb.db"
    _mk_plain(db, ((1, "长" * 300), (2, "短"), (3, "长" * 299), (4, "更短")))
    calls = []

    class RecModel:
        def embed(self, texts):
            calls.append(list(texts))
            return [[0.1] * E.DIM for _ in texts]

    monkeypatch.setattr(E, "get_model", lambda: RecModel())
    monkeypatch.setattr(E, "current_model_sha256", lambda: "")
    out = E.run(db, batch=2)
    assert out["embedded"] == 4 and out["reused"] == 0
    assert [len(c) for c in calls] == [2, 2]
    assert max(len(t) for t in calls[0]) <= 2          # 短题同批
    assert min(len(t) for t in calls[1]) >= 299        # 长题同批


def test_run_reuses_unchanged_text_vectors(tmp_path, monkeypatch):
    """P1-1：同一题面复用旧向量，只重嵌题面变化/新增的题。"""
    src = tmp_path / "online.db"
    dst = tmp_path / "shadow.db"
    _mk_vec_source(src, ((1, "题A"), (2, "题B"), (3, "题C")), {1: 10.0, 2: 20.0, 3: 30.0})
    _mk_plain(dst, ((1, "题A"), (2, "题B改"), (3, "题C")))
    calls = []

    class RecModel:
        def embed(self, texts):
            calls.append(list(texts))
            return [[0.5] * E.DIM for _ in texts]

    monkeypatch.setattr(E, "get_model", lambda: RecModel())
    monkeypatch.setattr(E, "current_model_sha256", lambda: "sha-x")
    out = E.run(dst, batch=32, reuse_from=src)
    assert out["reused"] == 2 and out["embedded"] == 1
    assert calls == [["题B改"]]
    assert _vec_blob(dst, 1) == _vec_blob(src, 1)
    assert _vec_blob(dst, 3) == _vec_blob(src, 3)
    con = sqlite3.connect(str(dst))
    try:
        assert E.read_vec_meta(con)["model_sha256"] == "sha-x"
    finally:
        con.close()


def test_run_does_not_reuse_vectors_from_other_weights(tmp_path, monkeypatch):
    """P1-1：ONNX 权重 sha256 不一致（或旧库没记录）时退回全量重嵌。"""
    src = tmp_path / "online.db"
    dst = tmp_path / "shadow.db"
    _mk_vec_source(src, ((1, "题A"), (2, "题B")), {1: 10.0, 2: 20.0})
    _mk_plain(dst, ((1, "题A"), (2, "题B")))
    calls = []

    class RecModel:
        def embed(self, texts):
            calls.append(list(texts))
            return [[0.7] * E.DIM for _ in texts]

    monkeypatch.setattr(E, "get_model", lambda: RecModel())
    monkeypatch.setattr(E, "current_model_sha256", lambda: "sha-new")
    out = E.run(dst, batch=32, reuse_from=src)
    assert out["reused"] == 0 and out["embedded"] == 2
    assert sorted(t for batch in calls for t in batch) == ["题A", "题B"]
    assert _vec_blob(dst, 1) != _vec_blob(src, 1)


def test_run_reuse_false_forces_full_reembed(tmp_path, monkeypatch):
    """refresh --reembed 传 reuse=False 时必须全量重嵌，即使题面与权重都没变。"""
    src = tmp_path / "online.db"
    dst = tmp_path / "shadow.db"
    _mk_vec_source(src, ((1, "题A"), (2, "题B")), {1: 10.0, 2: 20.0})
    _mk_plain(dst, ((1, "题A"), (2, "题B")))

    class RecModel:
        def embed(self, texts):
            return [[0.7] * E.DIM for _ in texts]

    monkeypatch.setattr(E, "get_model", lambda: RecModel())
    monkeypatch.setattr(E, "current_model_sha256", lambda: "sha-x")
    out = E.run(dst, batch=32, reuse=False, reuse_from=src)
    assert out["reused"] == 0 and out["embedded"] == 2
    assert _vec_blob(dst, 1) != _vec_blob(src, 1)
    # 强制全量也必须记录本次权重指纹，不能写空串——否则下一次自动重嵌还会再全量一遍
    con = sqlite3.connect(str(dst))
    try:
        assert E.read_vec_meta(con)["model_sha256"] == "sha-x"
    finally:
        con.close()
    again = E.run(dst, batch=32, reuse_from=dst)
    assert again["reused"] == 2 and again["embedded"] == 0
