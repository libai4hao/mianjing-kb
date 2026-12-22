# -*- coding: utf-8 -*-
"""answer_overlay（迁移 032）：人工择优合并的答案重抽后不丢（2026-12-16 外部复核 P0-1）。"""
import csv
import hashlib

from mianjing_kb import answer_overlay as AO
from mianjing_kb import extract
from mianjing_kb.kb import config, db as kbdb


def _env(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    build.mkdir(parents=True)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "QUESTION_MD_DIR", corpus / "20-题库MD")
    (corpus / "20-题库MD").mkdir()
    return corpus, build


def _seed(conn, corpus, name, text):
    raw = text.encode("utf-8")
    p = corpus / name
    p.write_text(text, encoding="utf-8")
    h = hashlib.sha256(raw).hexdigest()[:16]
    conn.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (h, h, name, ".md", len(raw), str(p), "", "classified", "t", "now", "now"))
    conn.commit()
    return h, p


MD = """# 面试整理

1. 什么是 Redis 持久化？

RDB 快照与 AOF 日志两种方式。

2. Redis 为什么这么快？

纯内存操作加 IO 多路复用，单线程模型避免了锁竞争，减少了上下文切换开销。
"""


def test_migration_creates_answer_overlay(tmp_path, monkeypatch):
    _corpus, build = _env(tmp_path, monkeypatch)
    conn = kbdb.connect(build / "kb.sqlite")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "answer_overlay" in names
    conn.close()


def test_overlay_survives_reextract(tmp_path, monkeypatch):
    corpus, build = _env(tmp_path, monkeypatch)
    conn = kbdb.connect(build / "kb.sqlite")
    h, p = _seed(conn, corpus, "a.md", MD)
    rows = extract.extract_doc(h, p)
    extract.store(conn, h, rows)
    conn.commit()
    q = conn.execute("SELECT qid, q_key, q_norm_hash, a_text FROM questions ORDER BY qid").fetchone()
    # 对照：没有覆盖表时，重抽会用源文答案覆盖掉更完整的版本
    conn.execute("UPDATE questions SET a_text=? WHERE qid=?", ("人工择优后的完整答案（更长版本）", q["qid"]))
    conn.commit()
    extract.store(conn, h, rows)
    conn.commit()
    assert conn.execute("SELECT a_text FROM questions WHERE q_key=?", (q["q_key"],)).fetchone()[0] \
        == rows[0]["a_text"]  # 旧行为：退回截断版

    # 写入覆盖表后：重抽仍保留人工合并版
    full = "人工择优后的完整答案（更长版本）"
    AO.upsert(conn, [{
        "q_key": q["q_key"], "q_norm_hash": q["q_norm_hash"], "a_text": full,
        "a_text_sha256": AO.sha256_text(full), "batch": "test", "note": None,
        "created_at": "2026-12-16T00:00:00"}])
    conn.commit()
    extract.store(conn, h, rows)
    conn.commit()
    got = conn.execute("SELECT a_text, answer_state FROM questions WHERE q_key=?",
                       (q["q_key"],)).fetchone()
    assert got["a_text"] == full
    assert got["answer_state"] == "ok"
    conn.close()


def test_collect_entries_verifies_sha(tmp_path, monkeypatch):
    corpus, build = _env(tmp_path, monkeypatch)
    conn = kbdb.connect(build / "kb.sqlite")
    h, p = _seed(conn, corpus, "a.md", MD)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    q = conn.execute("SELECT qid, q_key, q_norm_hash, a_text FROM questions ORDER BY qid").fetchone()
    plan = tmp_path / "plan.csv"
    cols = ["keeper_qid", "donor_qid", "q_norm_hash", "q_text", "old_sha256", "new_sha256",
            "old_len", "new_len", "change_kind", "note"]
    good_sha = AO.sha256_text(q["a_text"])
    with open(plan, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerow({"keeper_qid": q["qid"], "donor_qid": 999, "q_norm_hash": q["q_norm_hash"],
                    "q_text": "x", "old_sha256": "0", "new_sha256": good_sha,
                    "old_len": 1, "new_len": len(q["a_text"]), "change_kind": "manual_upgrade",
                    "note": "n"})
        w.writerow({"keeper_qid": q["qid"], "donor_qid": 999, "q_norm_hash": q["q_norm_hash"],
                    "q_text": "x", "old_sha256": "0", "new_sha256": "deadbeef",
                    "old_len": 1, "new_len": 1, "change_kind": "manual_upgrade", "note": ""})
    res = AO.collect_entries(conn, plan, "b")
    assert len(res["entries"]) == 1
    assert len(res["mismatch"]) == 1
    # 非 manual_upgrade 行（格式等价）不导入
    plan2 = tmp_path / "plan2.csv"
    with open(plan2, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerow({"keeper_qid": q["qid"], "donor_qid": 1, "q_norm_hash": q["q_norm_hash"],
                    "q_text": "x", "old_sha256": "0", "new_sha256": good_sha,
                    "old_len": 1, "new_len": 1, "change_kind": "equiv", "note": ""})
    assert AO.load_plan_rows(plan2) == []
    conn.close()


def test_cli_apply_imports_plan(tmp_path, monkeypatch):
    corpus, build = _env(tmp_path, monkeypatch)
    dbp = build / "kb.sqlite"
    conn = kbdb.connect(dbp)
    h, p = _seed(conn, corpus, "a.md", MD)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    q = conn.execute("SELECT qid, q_norm_hash, a_text FROM questions ORDER BY qid").fetchone()
    conn.close()
    plan = tmp_path / "plan.csv"
    cols = ["keeper_qid", "donor_qid", "q_norm_hash", "q_text", "old_sha256", "new_sha256",
            "old_len", "new_len", "change_kind", "note"]
    with open(plan, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerow({"keeper_qid": q["qid"], "donor_qid": 1, "q_norm_hash": q["q_norm_hash"],
                    "q_text": "x", "old_sha256": "0", "new_sha256": AO.sha256_text(q["a_text"]),
                    "old_len": 1, "new_len": len(q["a_text"]), "change_kind": "manual_upgrade",
                    "note": ""})
    rc = AO.main(["--db", str(dbp), "--batch", "test-batch", "--plan", str(plan), "--apply"])
    assert rc == 0
    conn = kbdb.connect(dbp, create=False, readonly=True)
    assert conn.execute("SELECT COUNT(*) FROM answer_overlay").fetchone()[0] == 1
    conn.close()


def test_cli_apply_aborts_on_mismatch(tmp_path, monkeypatch):
    """计划与库内现状不一致时 --apply 整体中止（不写库、返回非零），不能静默只导一部分。"""
    corpus, build = _env(tmp_path, monkeypatch)
    dbp = build / "kb.sqlite"
    conn = kbdb.connect(dbp)
    h, p = _seed(conn, corpus, "a.md", MD)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    q = conn.execute("SELECT qid, q_norm_hash, a_text FROM questions ORDER BY qid").fetchone()
    conn.close()
    plan = tmp_path / "plan.csv"
    cols = ["keeper_qid", "donor_qid", "q_norm_hash", "q_text", "old_sha256", "new_sha256",
            "old_len", "new_len", "change_kind", "note"]
    with open(plan, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerow({"keeper_qid": q["qid"], "donor_qid": 1, "q_norm_hash": q["q_norm_hash"],
                    "q_text": "x", "old_sha256": "0", "new_sha256": AO.sha256_text(q["a_text"]),
                    "old_len": 1, "new_len": len(q["a_text"]), "change_kind": "manual_upgrade",
                    "note": ""})
        w.writerow({"keeper_qid": q["qid"], "donor_qid": 2, "q_norm_hash": q["q_norm_hash"],
                    "q_text": "x", "old_sha256": "0", "new_sha256": "deadbeef",
                    "old_len": 1, "new_len": 1, "change_kind": "manual_upgrade", "note": ""})
    rc = AO.main(["--db", str(dbp), "--batch", "test-batch", "--plan", str(plan), "--apply"])
    assert rc == 2
    conn = kbdb.connect(dbp, create=False, readonly=True)
    assert conn.execute("SELECT COUNT(*) FROM answer_overlay").fetchone()[0] == 0
    conn.close()
    # 显式 --allow-partial 才写入已验证的那条
    rc = AO.main(["--db", str(dbp), "--batch", "test-batch", "--plan", str(plan),
                  "--apply", "--allow-partial"])
    assert rc == 0
    conn = kbdb.connect(dbp, create=False, readonly=True)
    assert conn.execute("SELECT COUNT(*) FROM answer_overlay").fetchone()[0] == 1
    conn.close()


def test_overlay_skips_rejected(tmp_path, monkeypatch):
    """人工驳回（answer_state='rejected'）的题不被覆盖表翻回 ok。"""
    corpus, build = _env(tmp_path, monkeypatch)
    conn = kbdb.connect(build / "kb.sqlite")
    h, p = _seed(conn, corpus, "a.md", MD)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    q = conn.execute("SELECT qid, q_key, q_norm_hash FROM questions ORDER BY qid").fetchone()
    full = "人工择优后的完整答案（更长版本）"
    AO.upsert(conn, [{
        "q_key": q["q_key"], "q_norm_hash": q["q_norm_hash"], "a_text": full,
        "a_text_sha256": AO.sha256_text(full), "batch": "test", "note": None,
        "created_at": "2026-12-16T00:00:00"}])
    conn.execute("UPDATE questions SET a_text='', answer_state='rejected' WHERE qid=?", (q["qid"],))
    conn.commit()
    assert extract.apply_answer_overlays(conn, h) == 0
    got = conn.execute("SELECT a_text, answer_state FROM questions WHERE qid=?",
                       (q["qid"],)).fetchone()
    assert got["a_text"] == "" and got["answer_state"] == "rejected"
    conn.close()


def test_overlay_skips_excluded_and_retired(tmp_path, monkeypatch):
    """2026-12-22 评审 P0-1：`record_status` 为 excluded/retired 的题不套覆盖表。

    覆盖表只该补答案：把排除/退役题写回 `answer_state='ok'` 会让 record_status 停在
    excluded/retired，正好落进 `answer_state.reconcile_record_status` 要抓的不一致。
    """
    corpus, build = _env(tmp_path, monkeypatch)
    conn = kbdb.connect(build / "kb.sqlite")
    h, p = _seed(conn, corpus, "a.md", MD)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    q = conn.execute("SELECT qid, q_key, q_norm_hash FROM questions ORDER BY qid").fetchone()
    full = "人工择优后的完整答案（更长版本）"
    AO.upsert(conn, [{
        "q_key": q["q_key"], "q_norm_hash": q["q_norm_hash"], "a_text": full,
        "a_text_sha256": AO.sha256_text(full), "batch": "test", "note": None,
        "created_at": "2026-12-22T00:00:00"}])
    conn.execute("UPDATE questions SET record_status='excluded' WHERE qid=?", (q["qid"],))
    conn.commit()
    assert extract.apply_answer_overlays(conn, h) == 0
    got = conn.execute("SELECT a_text, answer_state, record_status FROM questions WHERE qid=?",
                       (q["qid"],)).fetchone()
    assert got["a_text"] != full and got["record_status"] == "excluded"

    conn.execute("UPDATE questions SET record_status='retired' WHERE qid=?", (q["qid"],))
    conn.commit()
    assert extract.apply_answer_overlays(conn, h) == 0
    got = conn.execute("SELECT a_text, record_status FROM questions WHERE qid=?",
                       (q["qid"],)).fetchone()
    assert got["a_text"] != full and got["record_status"] == "retired"
    conn.close()


def test_overlay_skips_toc_noise(tmp_path, monkeypatch):
    """2026-12-22 复核 P2-2：`toc_noise`（目录噪声）同样不被覆盖表翻回 ok。

    原护栏只挡 `rejected`；`toc_noise` 且 record_status 仍是 active 的历史脏行会被
    覆盖表写成 `answer_state='ok'`，与"人工结论不被翻回"的意图不符。
    """
    corpus, build = _env(tmp_path, monkeypatch)
    conn = kbdb.connect(build / "kb.sqlite")
    h, p = _seed(conn, corpus, "a.md", MD)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    q = conn.execute("SELECT qid, q_key, q_norm_hash FROM questions ORDER BY qid").fetchone()
    full = "人工择优后的完整答案（更长版本）"
    AO.upsert(conn, [{
        "q_key": q["q_key"], "q_norm_hash": q["q_norm_hash"], "a_text": full,
        "a_text_sha256": AO.sha256_text(full), "batch": "test", "note": None,
        "created_at": "2026-12-22T00:00:00"}])
    conn.execute("UPDATE questions SET answer_state='toc_noise' WHERE qid=?", (q["qid"],))
    conn.commit()
    assert extract.apply_answer_overlays(conn, h) == 0
    got = conn.execute("SELECT a_text, answer_state FROM questions WHERE qid=?",
                       (q["qid"],)).fetchone()
    assert got["answer_state"] == "toc_noise" and got["a_text"] != full
    conn.close()


def test_list_reports_entries_and_orphans(tmp_path, monkeypatch, capsys):
    """--list 列出覆盖表条目、库内是否已套回，并暴露 q_key 悬空的孤儿（复核 F4/F7）。"""
    import json
    corpus, build = _env(tmp_path, monkeypatch)
    dbp = build / "kb.sqlite"
    conn = kbdb.connect(dbp)
    h, p = _seed(conn, corpus, "a.md", MD)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    q = conn.execute("SELECT qid, q_key, q_norm_hash FROM questions ORDER BY qid").fetchone()
    full = "人工择优后的完整答案（更长版本）"
    AO.upsert(conn, [
        {"q_key": q["q_key"], "q_norm_hash": q["q_norm_hash"], "a_text": full,
         "a_text_sha256": AO.sha256_text(full), "batch": "test", "note": None,
         "created_at": "2026-12-16T00:00:00"},
        {"q_key": "gone-doc:deadbeefdeadbeef", "q_norm_hash": "deadbeefdeadbeef",
         "a_text": "orphan", "a_text_sha256": AO.sha256_text("orphan"), "batch": "test",
         "note": None, "created_at": "2026-12-16T00:00:01"},
    ])
    conn.commit()
    conn.close()
    capsys.readouterr()
    assert AO.main(["--db", str(dbp), "--list"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["overlay_total"] == 2
    assert out["orphans"] == ["gone-doc:deadbeefdeadbeef"]
    by_key = {e["q_key"]: e for e in out["entries"]}
    assert by_key[q["q_key"]]["orphan"] is False
    assert by_key[q["q_key"]]["sha_ok"] is True
    assert by_key[q["q_key"]]["current_synced"] is False   # 尚未 apply_answer_overlays
