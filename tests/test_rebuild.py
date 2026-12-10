# -*- coding: utf-8 -*-
"""rebuild 回归（S5）：一条命令的步骤顺序、失败即停、check-only 不写库。"""
import json

import pytest

from mianjing_kb import rebuild
from mianjing_kb.kb import db


@pytest.fixture()
def kdb(tmp_path):
    p = tmp_path / "kb.sqlite"
    db.connect(p).close()
    return p


@pytest.fixture()
def fake_steps(monkeypatch, tmp_path):
    """把子进程换成记录器，备份换成草稿文件。"""
    seen: list[dict] = []

    def fake_run(args, env, timeout=None):
        seen.append({"cmd": args, "env": env})
        return {"cmd": " ".join(args), "exit": 0, "stdout": json.dumps({"ok": True}), "stderr": ""}

    monkeypatch.setattr(rebuild, "_run", fake_run)
    backups: list[str] = []
    monkeypatch.setattr(rebuild.db, "backup_db",
                        lambda path, *a, **k: backups.append(str(path)) or
                        (tmp_path / "backups" / "fake.db"))
    return seen, backups


def test_chain_order_and_backup(kdb, fake_steps):
    seen, backups = fake_steps
    rep = rebuild.rebuild(kdb, doc_list="list.txt")
    assert rep["ok"] is True
    names = [s["name"] for s in rep["steps"]]
    assert names == ["chunk_regress", "extract", "canonical", "refresh"]
    assert backups, "写库前必须热备份"
    extract = next(" ".join(s["cmd"]) for s in seen if "extract.py" in s["cmd"][0])
    assert "--doc-list list.txt" in extract
    refresh = next(" ".join(s["cmd"]) for s in seen if "refresh.py" in s["cmd"][0])
    assert refresh.endswith("--reembed")


def test_stop_on_extract_failure(kdb, monkeypatch, tmp_path):
    calls: list[str] = []

    def fake_run(args, env, timeout=None):
        calls.append(args[0])
        fail = "extract.py" in args[0]
        return {"cmd": " ".join(args), "exit": 1 if fail else 0,
                "stdout": "", "stderr": "boom"}

    monkeypatch.setattr(rebuild, "_run", fake_run)
    monkeypatch.setattr(rebuild.db, "backup_db", lambda *a, **k: tmp_path / "b.db")
    rep = rebuild.rebuild(kdb)
    assert rep["ok"] is False
    assert "extract 失败" in rep["why"]
    assert not any("canonical.py" in c for c in calls)
    assert not any("refresh.py" in c for c in calls)


def test_check_only_does_not_write(kdb, fake_steps):
    seen, backups = fake_steps
    rep = rebuild.rebuild(kdb, check_only=True)
    assert rep["ok"] is True and rep["backup"] is None
    assert backups == []
    assert [s["name"] for s in rep["steps"]] == ["chunk_regress"]


def test_blocked_by_pending_destructive_migration(kdb, monkeypatch):
    monkeypatch.setitem(db.DESTRUCTIVE_MIGRATIONS, "999_fake", "假迁移")
    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS, ("999_fake", lambda conn: None)])
    rep = rebuild.rebuild(kdb)
    assert rep["ok"] is False
    assert "999_fake" in rep["why"] and "rehearse_migrate" in rep["why"]
    assert rep["steps"] == []
