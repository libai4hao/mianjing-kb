# -*- coding: utf-8 -*-
"""T31 `kb status` 测试：只读汇总、门禁过期判定、缺库不崩。"""
import json

import pytest

from mianjing_kb import status as ks
from mianjing_kb.kb import config, db as kbdb, wlock


@pytest.fixture()
def mini_env(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    build.mkdir(parents=True)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")

    con = kbdb.connect(build / "kb.sqlite")
    con.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at, topic) "
        "VALUES ('h1', ?, '甲.pdf', '.pdf', 1, 'x/甲.pdf', '02', 'processed', 't', 'now', 'now', 'JVM')",
        ("h1" + "0" * 48,))
    con.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) "
        "VALUES (1, 'h1', 1, '什么是JVM？', '答案', '八股', 'high', '什么是jvm', 'x', 0, 0, 1, 'now')")
    con.execute(
        "INSERT INTO document_products (doc_hash, text_source, questions_n, extracted_at, updated_at) "
        "VALUES ('h1', 'md', 0, NULL, 'now')")
    con.execute(
        "INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, labeled_at, review_state) "
        "VALUES (1, 'JVM', '八股', 3, '[]', 'now', 'pending')")
    con.commit()
    con.close()
    yield build


def test_collect_reports_pipeline_counts(mini_env):
    data = ks.collect()
    assert data["kb"]["source"]["total"] == 1
    assert data["kb"]["source"]["ingested"] == 1
    assert data["kb"]["products"]["not_extracted"] == 1
    assert data["kb"]["pipeline"]["pending_extract"] == 1
    assert data["kb"]["questions"]["missing_topic"] == 0
    assert data["kb"]["questions"]["with_topic"] == 1
    assert data["kb"]["labels"]["review_pending"] == 1
    assert data["gates"]["state"] == "MISSING"
    assert any("门禁" in x for x in data["attention"])


def test_gate_report_stale_when_db_changes(mini_env):
    build = mini_env
    report = {
        "summary": {"at": "2026-11-19T10:00:00", "verdict": "PASS", "hard_fail": 0,
                    "gates": {"G1": "PASS"},
                    "db_identity": {"kb": {"path": "x", "size_bytes": 1, "mtime_ns": 1},
                                    "out": {"path": "y", "missing": True}}},
        "gates_detail": [],
    }
    (build / "verify_report.json").write_text(json.dumps(report), encoding="utf-8")
    data = ks.collect()
    assert data["gates"]["state"] == "STALE"
    assert any("kb" in r for r in data["gates"]["stale_reasons"])
    # P0-2：过期报告里的 PASS 不能当成结论（docs/47）
    assert data["gates"]["effective_verdict"] == "INVALID"
    text = ks.render_text(data)
    assert "INVALID" in text and "已过期" in text


def test_gate_line_marks_stale_verdict_invalid():
    stale = ks._gate_line({"state": "STALE", "verdict": "PASS", "stale": True,
                           "effective_verdict": "INVALID", "at": "2026-11-23T02:34:09"})
    assert "INVALID" in stale and "已过期" in stale
    fresh = ks._gate_line({"state": "PASS", "verdict": "PASS", "stale": False,
                           "effective_verdict": "PASS", "at": "2026-11-23T03:00:00"})
    assert "verdict=PASS" in fresh and "INVALID" not in fresh


@pytest.mark.parametrize("raw", ["ABORT", "ROLLED_BACK", "ROLLBACK_FAILED", "UNKNOWN", None, ""])
def test_gate_unknown_verdict_is_invalid(mini_env, raw):
    """ISSUE-02：只有明确的 PASS/FAIL 才是结论；中断/回滚/缺失一律 INVALID。

    旧实现 `("FAIL" if verdict == "FAIL" else "PASS")` 会把 ABORT 当 PASS。
    """
    build = mini_env
    kb_id = ks._identity(config.DB_PATH)
    out_id = ks._identity(build / "missing-output.db")
    summary = {"at": "2026-11-23T10:00:00", "hard_fail": 0, "gates": {},
               "db_identity": {"kb": kb_id, "out": out_id}}
    if raw is not None:
        summary["verdict"] = raw
    (build / "verify_report.json").write_text(
        json.dumps({"summary": summary, "gates_detail": []}), encoding="utf-8")
    gates = ks._gate_summary(build, kb_id, out_id)
    assert gates["state"] == "INVALID"
    assert gates["verdict"] == "INVALID"
    assert "门禁 INVALID" in ks.collect()["attention"]
    line = ks._gate_line(gates)
    assert "verdict=PASS" not in line


def test_gate_fresh_pass_stays_pass(mini_env):
    build = mini_env
    kb_id = ks._identity(config.DB_PATH)
    out_id = ks._identity(build / "missing-output.db")
    report = {"summary": {"at": "2026-11-23T10:00:00", "verdict": "PASS", "hard_fail": 0,
                          "gates": {}, "db_identity": {"kb": kb_id, "out": out_id}},
              "gates_detail": []}
    (build / "verify_report.json").write_text(json.dumps(report), encoding="utf-8")
    gates = ks._gate_summary(build, kb_id, out_id)
    assert gates["state"] == "PASS" and gates["verdict"] == "PASS"


def test_missing_kb_does_not_crash(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    build.mkdir(parents=True)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    data = ks.collect()
    assert data["kb"] == {"present": False}
    assert data["retrieval"]["present"] is False
    assert "kb.sqlite 不存在" in data["attention"]


def test_render_text_contains_sections(mini_env):
    text = ks.render_text(ks.collect())
    for section in ("[源]", "[处理]", "[题]", "[打标]", "[检索库]", "[门禁]"):
        assert section in text


def test_render_text_surfaces_retryable_llm_error(mini_env):
    """P1-2 的另一半：库里遗留的 llm_error 必须显式可见，不能被"补答/拒答"两列掩盖。"""
    build = mini_env
    con = kbdb.connect(build / "kb.sqlite")
    con.execute("UPDATE questions SET a_text='', answer_source='llm_error' WHERE qid=1")
    con.commit()
    con.close()
    text = ks.render_text(ks.collect())
    assert "待重试 llm_error 1" in text


def test_sql_error_renders_unknown_not_zero(tmp_path):
    """#57：聚合 SQL 失败必须显式未知（None → "-"），不能伪装成健康的 0。"""
    import sqlite3 as s3

    from mianjing_kb import status as ks
    con = s3.connect(":memory:")
    assert ks._scalar(con, "SELECT COUNT(*) FROM missing_table") is None
    assert ks._fmt(None) == "-"
    con.close()


def test_lock_summary_ignores_released_permanent_advisory_lock_file(mini_env):
    """wlock 文件永久保留；释放后不应继续显示为活跃锁。"""
    build = mini_env
    with wlock.write_lock("kb", tool="test", build_dir=build):
        active = ks._lock_summary(build)
        assert active["kb.lock"]["state"] == "ACTIVE"
        assert active["kb.lock"]["tool"] == "test"

    # 文件仍然存在，但 OS advisory lock 已释放。
    assert (build / "locks" / "kb.lock").exists()
    assert "kb.lock" not in ks._lock_summary(build)


def test_lock_summary_keeps_refresh_exclusive_file_visible(mini_env):
    """refresh.lock 采用 O_EXCL 文件互斥，残留文件仍阻止 refresh，状态页须显示。"""
    build = mini_env
    (build / "refresh.lock").write_text("12345", encoding="utf-8")
    item = ks._lock_summary(build)["refresh.lock"]
    assert item["state"] == "BLOCKING"
    assert item["raw"] == "12345"


def test_answer_state_line_label_matches_content(mini_env):
    """R6-36：by_answer_state 行标签误写"答案来源"——来源是下面补答/拒答行
    （by_answer_source），名实不符。修复：状态行标签改"答案状态"，aux 行锚点同步。"""
    build = mini_env
    con = kbdb.connect(build / "kb.sqlite")
    con.execute("UPDATE questions SET answer_state='ok', answer_source='llm' WHERE qid=1")
    con.commit()
    con.close()
    text = ks.render_text(ks.collect())
    assert "答案状态" in text
    assert "答案来源" not in text
    assert "补答 llm" in text
