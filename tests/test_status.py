"""状态常量（T13）：常量与 schema CHECK 枚举不许漂移，分组语义有守护。"""
import json
import re
import sqlite3

import pytest

from mianjing_kb.kb import db, status


def _cols_sql(tmp_path):
    conn = db.connect(tmp_path / "kb.sqlite")
    sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='source_documents'").fetchone()[0]
    conn.close()
    return sql


def _check_enum(sql: str) -> set[str]:
    m = re.search(r"CHECK\s*\(\s*status IN\s*\(([^)]*)\)", sql, re.S)
    assert m, "source_documents.status 的 CHECK 约束没找到"
    return set(re.findall(r"'([a-z_]+)'", m.group(1)))


def test_all_matches_schema_check_enum(tmp_path):
    """status.ALL 必须与 001_init.sql 的 CHECK 枚举逐字一致（新增状态两边一起改）。"""
    assert _check_enum(_cols_sql(tmp_path)) == set(status.ALL)


def test_every_status_is_insertable_and_unknown_is_rejected(tmp_path):
    conn = db.connect(tmp_path / "kb.sqlite")
    for i, st in enumerate(status.ALL):
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, src_path, dir_path, "
            "status, batch_id, first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"h{i}", "x" * 64, "a.pdf", "/a.pdf", "", st, "b", "t", "t"))
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, src_path, dir_path, "
            "status, batch_id, first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("bogus", "x" * 64, "a.pdf", "/a.pdf", "", "classifed", "b", "t", "t"))
    conn.close()


def test_sql_in_renders_and_validates():
    assert status.sql_in((status.CLASSIFIED, status.SUPERSEDED)) == "('classified','superseded')"
    with pytest.raises(ValueError):
        status.sql_in(("classifed",))


def test_groups_semantics():
    """题池认内容池三态（含处理中/已处理）；已退役/隔离不进后继记录有效态。"""
    assert status.EXTRACTABLE == (status.CLASSIFIED, status.PROCESSING, status.PROCESSED)
    assert set(status.RETIRED) == {status.SUPERSEDED, status.ABSENT}
    assert status.QUARANTINED not in status.SUCCESSOR_OK
    assert status.SUPERSEDED not in status.SUCCESSOR_OK
    assert status.CLASSIFIED in status.SUCCESSOR_OK
    # 预留态必须都真实存在于枚举里（doctor 检查用）
    assert all(v in status.ALL for v in status.RESERVED)


def _fake_status_data():
    return {
        "generated_at": "2026-12-19T01:00:00",
        "paths": {"corpus": "C", "build": "B", "kb": "K", "retrieval": "R"},
        "kb": {
            "source": {"total": 10, "ingested": 8, "pending_classify": 1,
                       "superseded": 1, "rejected": 0},
            "products": {"total": 7, "zero_questions": 1, "not_indexed": 0},
            "pipeline": {"pending_extract": 1, "pending_product": 0},
            "questions": {"total": 100, "with_topic": 90, "missing_topic": 10,
                          "with_difficulty": 80, "with_tags": 70, "with_q_key": 100},
            "labels": {"staging": 2, "review_pending": 1, "golden": 5},
        },
        "retrieval": {"questions": 95, "vec_questions": 95, "question_tags": 70},
        "gates": {"state": "PASS", "verdict": "PASS", "at": "2026-12-19T00:59:00", "stale": False},
        "attention": [],
        "locks": [],
    }


def test_render_markdown_contains_auto_warning_and_numbers(tmp_path):
    from mianjing_kb import status as st
    md = st.render_markdown(_fake_status_data())
    assert "禁止手改" in md and "题目：总数 100" in md and "检索库：题 95" in md
    assert "> 状态：现行（自动生成）" in md and "<CORPUS_ROOT>" in md
    assert "C:" not in md and "\\" not in md
    out = tmp_path / "CURRENT_STATUS.md"
    out.write_text(md, encoding="utf-8")
    assert out.is_file() and "2026-12-19T01:00:00" in out.read_text(encoding="utf-8")


def test_write_doc_cli(monkeypatch, tmp_path, capsys):
    from mianjing_kb import status as st
    monkeypatch.setattr(st, "collect", _fake_status_data)
    out = tmp_path / "S.md"
    assert st.main(["--write-doc", str(out)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["written"] == str(out)
    assert "当前状态（自动生成）" in out.read_text(encoding="utf-8")
