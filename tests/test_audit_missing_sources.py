# -*- coding: utf-8 -*-
"""T44 #25：audit 遗漏源不保留陈旧 pass（撤销只针对 audit 私有行，md-dir 行不碰）。"""

from mianjing_kb import gate
from mianjing_kb.kb import db as kbdb


def _conn(tmp_path):
    conn = kbdb.connect(str(tmp_path / "kb.sqlite"))
    return conn


def _gate_row(conn, md_path, doc_hash, verdict):
    conn.execute(
        "INSERT INTO gate_results (md_path, doc_hash, visible_chars, cjk_chars, cjk_ratio,"
        " garbled_ratio, valid_ratio, verdict, checked_at, md_hash)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (md_path, doc_hash, 100, 90, 0.9, 0.0, 0.9, verdict, "2026-12-15 00:00:00", None))


def _source_row(conn, doc_hash, gate_result):
    conn.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes,"
        " src_path, gate_result, batch_id, status, first_seen_at, last_seen_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (doc_hash, "sha-" + doc_hash, "f.pdf", ".pdf", 1, "f.pdf", gate_result,
         "test-batch", "classified", "2026-12-15", "2026-12-15"))


def test_uncovered_audit_rows_only_counts_audit_owned(tmp_path):
    """md-dir 写的行 doc_hash 为 NULL，不属于 audit，不能被这条判据卷进来。"""
    conn = _conn(tmp_path)
    try:
        _gate_row(conn, "a.md", "h1", "pass")
        _gate_row(conn, "b.md", None, "pass")      # md-dir 口径
        _gate_row(conn, "c.md", "h2", "pass")
        conn.commit()
        got = {r["md_path"] for r in gate.uncovered_audit_rows(conn, {"h2"})}
        assert got == {"a.md"}
    finally:
        conn.close()


def test_revoke_uncovered_passes_marks_review_and_syncs_source(tmp_path):
    conn = _conn(tmp_path)
    try:
        _gate_row(conn, "a.md", "h1", "pass")
        _gate_row(conn, "b.md", "h2", "fail")      # 本来就不是 pass，不该被"撤销"
        _source_row(conn, "h1", "pass")
        _source_row(conn, "h2", "fail")
        conn.commit()
        uncovered = gate.uncovered_audit_rows(conn, set())
        assert len(uncovered) == 2
        assert gate.revoke_uncovered_passes(conn, uncovered) == 1
        conn.commit()
        assert conn.execute("SELECT verdict FROM gate_results WHERE md_path='a.md'").fetchone()[0] == "review"
        assert conn.execute("SELECT gate_result FROM source_documents WHERE doc_hash='h1'").fetchone()[0] == "review"
        assert "[audit-missing]" in conn.execute(
            "SELECT note FROM source_documents WHERE doc_hash='h1'").fetchone()[0]
        # fail 行原样保留
        assert conn.execute("SELECT verdict FROM gate_results WHERE md_path='b.md'").fetchone()[0] == "fail"
    finally:
        conn.close()


def test_covered_rows_are_not_revoked(tmp_path):
    conn = _conn(tmp_path)
    try:
        _gate_row(conn, "a.md", "h1", "pass")
        conn.commit()
        assert gate.uncovered_audit_rows(conn, {"h1"}) == []
    finally:
        conn.close()


def test_cli_strict_missing_returns_nonzero(tmp_path, monkeypatch, capsys):
    """--strict-missing：有未覆盖 pass 时非 0 退出（CI 用）。"""
    import json
    build, corpus, md_root = tmp_path / "build", tmp_path / "corpus", tmp_path / "md"
    for d in (build, corpus, md_root):
        d.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    (build / "registry.json").write_text(json.dumps([
        {"rel": "src\\foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java",
         "doc_hash": "deadbeef00"}], ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(
        json.dumps([{"rel": "src\\foo.pdf", "ok": True}], ensure_ascii=False), encoding="utf-8")
    (md_root / "题库" / "Java").mkdir(parents=True)
    (md_root / "题库" / "Java" / "foo.md").write_text("中文内容" * 60, encoding="utf-8")

    db_path = tmp_path / "kb.sqlite"
    conn = kbdb.connect(str(db_path))
    _gate_row(conn, str(md_root / "题库" / "Java" / "old.md"), "stale-hash", "pass")
    conn.commit()
    conn.close()

    rc = gate.main(["--audit", "--db", str(db_path), "--strict-missing", "--out",
                    str(build / "r.json")])
    assert rc == 1
    assert "strict-missing" in capsys.readouterr().err
