# -*- coding: utf-8 -*-
"""2026-12-20 复核补丁：answer_state 与 record_status 对账（历史脏行、反向遗留、驳回不降级 retired）。"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from mianjing_kb import answer_backfill as ab
from mianjing_kb import answer_state as ast
from mianjing_kb.kb import db

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_record_status.py"
_spec = importlib.util.spec_from_file_location("reconcile_record_status", _SCRIPT)
rrs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rrs)


def _mem(rows):
    c = sqlite3.connect(":memory:")
    c.execute("create table questions(qid integer primary key, answer_state text, record_status text)")
    c.executemany("insert into questions values(?,?,?)", rows)
    return c


def test_apply_state_does_not_repair_legacy_dirty_row_but_reconcile_does():
    c = _mem([(1, "toc_noise", "active"), (2, "rejected", "active"), (3, "ok", "active"),
              (4, "toc_noise", "retired")])
    assert ast.apply_state(c, 1, "toc_noise") == 0          # 状态未变 → 不写（这正是需要对账的原因）
    found = ast.status_inconsistencies(c)
    assert found["should_be_excluded"] == 2 and found["sample_qids"]["should_be_excluded"] == [1, 2]
    dry = ast.reconcile_record_status(c)
    assert dry["applied"] is False and dry["fixed"] == 0
    assert c.execute("select record_status from questions where qid=1").fetchone()[0] == "active"
    res = ast.reconcile_record_status(c, apply=True)
    assert res["applied"] is True and res["fixed"] == 2
    assert [r[0] for r in c.execute("select record_status from questions order by qid")] == [
        "excluded", "excluded", "active", "retired"]           # retired 不降级、ok 不动
    assert ast.reconcile_record_status(c, apply=True)["fixed"] == 0   # 幂等


def test_reverse_leftover_is_reported_but_never_auto_revived():
    c = _mem([(1, "ok", "excluded"), (2, "toc_noise", "excluded")])
    res = ast.reconcile_record_status(c, apply=True)
    assert res["excluded_but_state_ok"] == 1 and res["sample_qids"]["excluded_but_state_ok"] == [1]
    assert c.execute("select record_status from questions where qid=1").fetchone()[0] == "excluded"


def test_old_schema_without_record_status_is_unsupported_not_error():
    c = sqlite3.connect(":memory:")
    c.execute("create table questions(qid integer primary key, answer_state text)")
    assert ast.status_inconsistencies(c)["supported"] is False
    assert ast.reconcile_record_status(c, apply=True)["fixed"] == 0


def _seed_real_db(path):
    conn = db.connect(path)
    for i, (st, rec) in enumerate([("ok", "active"), ("toc_noise", "active"), ("rejected", "active")], 1):
        conn.execute(
            "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, q_norm_hash, "
            "simhash, span_start, span_end, extracted_at, answer_state, record_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (i, "d1", i, f"q{i}", "", "八股", "high", f"q{i}", f"h{i}", 0, 0, 1, "now", st, rec))
    conn.commit()
    conn.close()


def test_script_dry_run_exit_code_then_apply_with_backup(tmp_path, capsys):
    path = tmp_path / "kb.sqlite"
    _seed_real_db(path)
    assert rrs.main(["--db", str(path)]) == 1                      # 只读：发现不一致 → 1，不写库
    out = json.loads(capsys.readouterr().out)
    assert out["should_be_excluded"] == 2 and out["applied"] is False
    con = sqlite3.connect(path)
    assert con.execute("select count(*) from questions where record_status='active'").fetchone()[0] == 3
    con.close()
    assert rrs.main(["--db", str(path), "--apply"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["fixed"] == 2 and out["backup"] and Path(out["backup"]).exists()
    assert rrs.main(["--db", str(path)]) == 0                      # 修复后一致 → 0
    capsys.readouterr()


def test_reject_rollback_keeps_retired_instead_of_demoting(tmp_path):
    path = tmp_path / "kb.sqlite"
    conn = db.connect(path)
    for i, rec in enumerate(["retired", "active"], 1):
        conn.execute(
            "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, q_norm_hash, "
            "simhash, span_start, span_end, extracted_at, answer_state, record_status, answer_source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (i, "d1", i, f"q{i}", "x", "八股", "high", f"q{i}", f"h{i}", 0, 0, 1, "now", "ok", rec, "llm"))
    conn.commit()
    ab.reject(conn, {1: "t", 2: "t"}, allow_source_answer=True)
    st = {r[0]: r[1] for r in conn.execute("select qid, record_status from questions")}
    assert st == {1: "retired", 2: "excluded"}


def test_reject_log_timestamp_strictly_increasing_even_in_same_millisecond():
    """同一题连续驳回不能因毫秒时间戳相同而撞 (qid, created_at) 主键。"""
    stamps = [ab._now_ms() for _ in range(300)]
    assert stamps == sorted(set(stamps)) and len(stamps) == 300


def test_script_entrypoint_survives_cp1252_stdout(tmp_path):
    """Windows 重定向输出时中文帮助/报错 JSON 不崩：脚本入口也走 configure_utf8_stdio。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONUTF8"] = "0"
    p = subprocess.run([sys.executable, str(_SCRIPT), "--help"], capture_output=True,
                       text=True, encoding="utf-8", env=env)
    assert p.returncode == 0, p.stderr
    assert "answer_state" in p.stdout
    p2 = subprocess.run([sys.executable, str(_SCRIPT), "--db", str(tmp_path / "面经库.sqlite")],
                        capture_output=True, text=True, encoding="utf-8", env=env)
    assert p2.returncode == 2, p2.stderr
    assert "数据库不存在" in p2.stdout


def test_script_malformed_db_exits_2_without_traceback(tmp_path, capsys):
    """坏库/非 SQLite 文件属于“库错误”退出码 2，不能冒泡成 1 与“只读发现脏行”混淆。"""
    bad = tmp_path / "not_a_db.sqlite"
    bad.write_text("not sqlite", encoding="utf-8")
    assert rrs.main(["--db", str(bad)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "ABORT" and "DatabaseError" in out["why"]
