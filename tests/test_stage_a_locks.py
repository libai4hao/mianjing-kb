# -*- coding: utf-8 -*-
"""阶段 A：reconvert / purge_origin 实际执行必须与 intake 共用 kb.lock。

T105 起同线程可重入，所以"别人持锁"一律用 `held_lock`（另一线程）表示。
"""
from mianjing_kb import purge_origin, reconvert
from mianjing_kb.kb import config, db


def test_purge_apply_refuses_when_kb_lock_held(tmp_path, capsys, held_lock):
    root = tmp_path / "src"
    root.mkdir()
    victim = root / "a.pdf"
    victim.write_bytes(b"victim")
    db_path = tmp_path / "kb.sqlite"

    with held_lock(db_path.parent, tool="intake"):
        rc = purge_origin.main(["--roots", str(root), "--db", str(db_path),
                                "--apply", "--yes"])
    assert rc == 2
    assert victim.exists()
    err = capsys.readouterr().err
    assert "ABORT" in err and "intake" in err


def test_purge_dry_run_does_not_need_lock(tmp_path, held_lock):
    root = tmp_path / "src"
    root.mkdir()
    db_path = tmp_path / "kb.sqlite"
    db.connect(db_path).close()
    with held_lock(db_path.parent, tool="intake"):
        assert purge_origin.main(["--roots", str(root), "--db", str(db_path)]) == 0


def test_reconvert_apply_refuses_when_kb_lock_held(tmp_path, monkeypatch, capsys, held_lock):
    build = tmp_path / "build"
    build.mkdir()
    (build / "convert_log.json").write_text("[]", encoding="utf-8")
    db_path = tmp_path / "kb.sqlite"
    db.connect(db_path).close()
    monkeypatch.setattr(reconvert, "BUILD", build)
    monkeypatch.setattr(config, "DB_PATH", db_path)

    with held_lock(db_path.parent, tool="intake"):
        assert reconvert.main([]) == 2
    err = capsys.readouterr().err
    assert "ABORT" in err and "intake" in err


def test_reconvert_dry_run_does_not_need_lock(tmp_path, monkeypatch, held_lock):
    build = tmp_path / "build"
    build.mkdir()
    (build / "convert_log.json").write_text("[]", encoding="utf-8")
    db_path = tmp_path / "kb.sqlite"
    db.connect(db_path).close()
    monkeypatch.setattr(reconvert, "BUILD", build)
    monkeypatch.setattr(config, "DB_PATH", db_path)

    with held_lock(db_path.parent, tool="intake"):
        assert reconvert.main(["--dry-run"]) == 0
