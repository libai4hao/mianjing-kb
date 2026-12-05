# -*- coding: utf-8 -*-
"""pilot 补答脚本的费用守卫：远程端点零价/无预算拒跑，预算超限停发。"""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_pilot():
    spec = importlib.util.spec_from_file_location(
        "pilot_answer_backfill", ROOT / "scripts" / "pilot_answer_backfill.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pilot = _load_pilot()


def test_remote_zero_price_rejected_before_touching_db(monkeypatch):
    """P1-2.1 同类缺口：配置解析在连库之前，远程零价必须直接拒跑、不发请求。"""
    monkeypatch.setattr(pilot.llm_client, "resolve_config",
                        lambda: {"model": "m", "base": "https://api.example.com/v1",
                                 "price": (0.0, 0.0), "local_endpoint": False})
    with pytest.raises(pilot.llm_client.ConfigError, match="价格"):
        pilot.main(["--db", "does-not-exist.sqlite"])


def test_remote_requires_budget(monkeypatch):
    monkeypatch.setattr(pilot.llm_client, "resolve_config",
                        lambda: {"model": "m", "base": "https://api.example.com/v1",
                                 "price": (1.0, 4.0), "local_endpoint": False})
    with pytest.raises(pilot.llm_client.ConfigError, match="budget"):
        pilot.main(["--db", "does-not-exist.sqlite"])


def test_cli_budget_nan_rejected():
    with pytest.raises(SystemExit) as ei:
        pilot.main(["--db", "x.sqlite", "--budget", "nan"])
    assert ei.value.code == 2


def test_budget_stops_submitting_and_records_cost(tmp_path, monkeypatch, capsys):
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE questions (qid INTEGER PRIMARY KEY, q_text TEXT, "
                 "answer_state TEXT, a_text TEXT)")
    for i in range(1, 6):
        conn.execute("INSERT INTO questions VALUES (?,?,?,?)",
                     (i, f"请详解 JVM 内存模型区域{i}", "boundary_gap", ""))
    conn.commit()
    conn.close()

    calls = []

    def fake_chat(cfg, system, user, **kw):
        calls.append(user)
        return {"text": "答案", "prompt_tokens": 500, "completion_tokens": 200}

    monkeypatch.setattr(pilot.llm_client, "chat", fake_chat)
    monkeypatch.setattr(pilot.llm_client, "resolve_config",
                        lambda: {"model": "m", "price": (1000.0, 1000.0),
                                 "local_endpoint": True, "base": "http://127.0.0.1:11434/v1"})
    rc = pilot.main(["--db", str(db), "--gap", "5", "--no-source", "0",
                     "--out", str(tmp_path / "out"), "--budget", "1.2"])
    assert rc == 0
    # 单题 (500+200)tok × 1000¥/M = 0.7 元：第 2 题后累计 1.4 > 1.2，停发剩余 3 题
    assert len(calls) == 2
    meta = json.loads(capsys.readouterr().out)
    assert meta["budget_stopped"] == 3 and meta["est_cost_yuan"] == 1.4
