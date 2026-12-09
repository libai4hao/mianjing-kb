# -*- coding: utf-8 -*-
"""intake 的判重行为：新增 / 重复 / 改名移动 / 删除后回归。"""
import json
import sqlite3
from pathlib import Path

import pytest

from mianjing_kb import intake
from mianjing_kb.intake import main
from kb import wlock


@pytest.fixture()
def corpus(tmp_path):
    root = tmp_path / "corpus"
    (root / "02-JVM").mkdir(parents=True)
    (root / "02-JVM" / "JVM面试题.pdf").write_bytes(b"%PDF-1.4 fake jvm content")
    (root / "12-综合题库").mkdir(parents=True)
    (root / "12-综合题库" / "笔记.md").write_text("内容", encoding="utf-8")
    (root / "99-重复文件待删").mkdir(parents=True)
    (root / "99-重复文件待删" / "旧件.pdf").write_bytes(b"%PDF-1.4 old dup")
    return root


def rows(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    out = conn.execute("SELECT * FROM source_documents").fetchall()
    conn.close()
    return out


def test_iter_files_skips_file_symlink(tmp_path, monkeypatch):
    """文件级 symlink 不登记，避免 stat 跟随到语料根外。"""
    root = tmp_path / "corpus"
    (root / "02").mkdir(parents=True)
    (root / "02" / "normal.md").write_text("正常", encoding="utf-8")
    (root / "02" / "link.md").write_text("链接", encoding="utf-8")
    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink",
                        lambda self: self.name == "link.md" or real_is_symlink(self))
    files = list(intake.iter_files(root, all_exts=True))
    assert [f[1] for f in files] == ["02/normal.md"]


def test_read_error_returns_nonzero(corpus, tmp_path, monkeypatch, capsys):
    """单个文件读失败必须让 pipeline 看到非零，不能静默成功。"""
    db_path = tmp_path / "kb.sqlite"

    def boom(_p):
        raise OSError("locked")

    monkeypatch.setattr(intake.hashing, "sha256_file_sized", boom)
    assert main(["--root", str(corpus), "--db", str(db_path)]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["error"] == 3


def test_first_scan_adds_and_quarantines(corpus, tmp_path, capsys):
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(corpus), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)

    assert summary["actions"]["added"] == 2
    assert summary["actions"]["quarantined"] == 1
    data = rows(db_path)
    assert len(data) == 3
    statuses = {r["file_name"]: r["status"] for r in data}
    assert statuses["旧件.pdf"] == "quarantined"
    assert statuses["JVM面试题.pdf"] == "pending_classify"


def test_rescan_is_idempotent(corpus, tmp_path, capsys):
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(corpus), "--db", str(db_path)])
    capsys.readouterr()
    main(["--root", str(corpus), "--db", str(db_path)])
    summary = json.loads(capsys.readouterr().out)

    assert summary["actions"]["duplicate"] == 3
    assert summary["actions"].get("added", 0) == 0
    assert len(rows(db_path)) == 3


def test_rename_is_moved_not_new(corpus, tmp_path, capsys):
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(corpus), "--db", str(db_path)])
    capsys.readouterr()

    (corpus / "02-JVM" / "JVM面试题.pdf").rename(corpus / "02-JVM" / "JVM面试题-改名.pdf")
    main(["--root", str(corpus), "--db", str(db_path)])
    summary = json.loads(capsys.readouterr().out)

    assert summary["actions"]["renamed"] == 1
    assert len(rows(db_path)) == 3
    renamed = [r for r in rows(db_path) if r["file_name"].endswith("改名.pdf")]
    # 改名只更新路径与文件名，不能把状态降级（否则已入库成果会被"回滚"）
    assert renamed and renamed[0]["status"] == "pending_classify"
    # renamed_from 记的是**旧**路径：记新路径会让"从哪来"读反（评审 Important#2）
    assert "renamed_from:02-JVM/JVM面试题.pdf" in renamed[0]["note"]
    conn = sqlite3.connect(str(db_path))
    ev = conn.execute("SELECT payload FROM document_events WHERE doc_hash=? AND kind='renamed_from'",
                      (renamed[0]["doc_hash"],)).fetchone()
    conn.close()
    assert ev and json.loads(ev[0])["rel"] == "02-JVM/JVM面试题.pdf"


def test_deleted_then_returned_is_resurrected(corpus, tmp_path, capsys):
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(corpus), "--db", str(db_path)])
    capsys.readouterr()

    target = corpus / "12-综合题库" / "笔记.md"
    raw = target.read_bytes()
    target.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE source_documents SET status='absent' WHERE file_name='笔记.md'")
    conn.commit()
    conn.close()

    target.write_bytes(raw)
    main(["--root", str(corpus), "--db", str(db_path)])
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["resurrected"] == 1


def test_same_path_new_content_retires_ghost(tmp_path, capsys):
    """F7：同路径换内容（OCR 合并/懒加载改写）→ 旧行退役 superseded，不再双份抽题。

    幽灵行：intake 只按 hash 判重，同路径新内容判 added 落新行，旧行（不同 hash）
    仍 classified——doc_pool 同路径双份抽题，G5 只查 src 存在拦不住。
    """
    root = tmp_path / "corpus"
    f = root / "12-综合题库" / "笔记.md"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"version 1")
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    capsys.readouterr()
    # 模拟旧行已有入库成果（classified）
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE source_documents SET status='classified'")
    conn.commit()
    conn.close()

    f.write_bytes(b"version 2 rewritten")          # 同路径、内容变了
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["added"] == 1
    assert summary["actions"].get("ghost_retired", 0) == 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    data = conn.execute("SELECT status, note FROM source_documents").fetchall()
    conn.close()
    assert len(data) == 2
    old = [r for r in data if r["status"] == "superseded"]
    new = [r for r in data if r["status"] == "pending_classify"]
    assert len(old) == 1 and len(new) == 1
    assert old[0]["note"].startswith("replaced_by:")


def test_rescan_after_retire_is_stable(tmp_path, capsys):
    """退役后再扫：新行正常 duplicate，旧行保持 superseded 不复活也不重复退役。"""
    root = tmp_path / "corpus"
    f = root / "12-综合题库" / "笔记.md"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"version 1")
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(root), "--db", str(db_path)])
    capsys.readouterr()
    f.write_bytes(b"version 2")
    main(["--root", str(root), "--db", str(db_path)])
    capsys.readouterr()

    main(["--root", str(root), "--db", str(db_path)])
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"].get("added", 0) == 0
    assert summary["actions"].get("ghost_retired", 0) == 0
    conn = sqlite3.connect(str(db_path))
    n_super = conn.execute("SELECT COUNT(*) FROM source_documents WHERE status='superseded'").fetchone()[0]
    conn.close()
    assert n_super == 1


def test_move_onto_occupied_path_retires_ghost(tmp_path, capsys):
    """F7 补遗（评审 Important#1）：移动/改名落到已占用路径 → 占用行同样退役。

    乙的内容改落到甲的路径：hash_b 行被改指过去，甲路径上 hash_a 的占用行若不清退，
    仍 classified、src 仍存在——doc_pool 同路径双份抽题 + hash_a 绑错内容，与原地
    改内容是同一故障模式。
    """
    root = tmp_path / "corpus"
    d = root / "02-JVM"
    d.mkdir(parents=True)
    (d / "甲.pdf").write_bytes(b"%PDF-1.4 jia")
    (d / "乙.pdf").write_bytes(b"%PDF-1.4 yi")
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(root), "--db", str(db_path)])
    capsys.readouterr()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE source_documents SET status='classified'")
    conn.commit()
    conn.close()

    (d / "甲.pdf").unlink()
    (d / "乙.pdf").rename(d / "甲.pdf")          # 乙的内容落到甲的路径上
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"].get("renamed", 0) + summary["actions"].get("moved", 0) == 1
    assert summary["actions"].get("ghost_retired", 0) == 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    data = conn.execute("SELECT status, note, file_name FROM source_documents").fetchall()
    conn.close()
    assert len(data) == 2
    old = [r for r in data if r["status"] == "superseded"]
    new = [r for r in data if r["status"] == "classified"]
    assert len(old) == 1 and old[0]["note"].startswith("replaced_by:")
    assert len(new) == 1 and new[0]["file_name"] == "甲.pdf"


def test_retire_preserves_existing_note(tmp_path, capsys):
    """评审 Minor#2：退役保留旧行原有 note 留痕（needs_convert 等），不整段覆盖。"""
    root = tmp_path / "corpus"
    d = root / "02-JVM"
    d.mkdir(parents=True)
    (d / "甲.pdf").write_bytes(b"%PDF-1.4 jia")
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(root), "--db", str(db_path)])
    capsys.readouterr()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE source_documents SET status='classified', note='needs_convert:1'")
    conn.commit()
    conn.close()

    (d / "甲.pdf").write_bytes(b"%PDF-1.4 jia-v2")     # 同路径换内容
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    conn = sqlite3.connect(str(db_path))
    note = conn.execute("SELECT note FROM source_documents WHERE status='superseded'").fetchone()[0]
    conn.close()
    assert note.startswith("replaced_by:")
    assert "needs_convert:1" in note


def test_dry_run_with_existing_db_does_not_write(corpus, tmp_path, capsys):
    """库已存在时 --dry-run 用只读连接，但仍要能口径一致地报重复数，且不写库（曾 crash）。"""
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(corpus), "--db", str(db_path)])
    capsys.readouterr()

    (corpus / "02-JVM" / "新增件.pdf").write_bytes(b"%PDF-1.4 brand new")
    assert main(["--root", str(corpus), "--db", str(db_path), "--dry-run"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"].get("candidate", 0) == 0   # 库已存在，不是候选统计模式
    assert summary["actions"]["added"] == 1
    assert summary["actions"]["duplicate"] == 3
    assert len(rows(db_path)) == 3                     # 只读，没新增行


def test_copy_in_staging_is_duplicate_not_moved(corpus, tmp_path, capsys):
    """往收件箱丢一份库内已有文件的副本：应判 duplicate，绝不能把库内记录"搬"到收件箱。"""
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(corpus), "--db", str(db_path)])
    capsys.readouterr()

    (corpus / "31-收件箱").mkdir()
    (corpus / "31-收件箱" / "JVM面试题.pdf").write_bytes((corpus / "02-JVM" / "JVM面试题.pdf").read_bytes())
    main(["--root", str(corpus), "--db", str(db_path)])
    summary = json.loads(capsys.readouterr().out)

    assert summary["actions"]["duplicate"] >= 1
    assert summary["actions"].get("moved", 0) == 0
    row = [r for r in rows(db_path) if r["file_name"] == "JVM面试题.pdf"][0]
    assert row["dir_path"] == "02-JVM"          # 原件位置没被副本夺走


def test_dry_run_writes_nothing(corpus, tmp_path, capsys):
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(corpus), "--db", str(db_path), "--dry-run"]) == 0
    capsys.readouterr()
    assert not db_path.exists()


def test_quarantine_copy_cannot_steal_path(tmp_path, capsys):
    """隔离区里的同内容件只算 duplicate，不允许把库内记录的路径改到 99/ 下。

    ADR D-12：曾出现 12-综合题库 的正式件被 99-重复文件待删 的同内容副本"夺主"，
    记录路径被改写、且混进了可入库清单。
    """
    root = tmp_path / "corpus"
    real = root / "12-综合题库" / "设计模式面试专题.md"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"same content")
    dup = root / "99-重复文件待删" / "12-综合题库" / "设计模式面试专题.md"
    dup.parent.mkdir(parents=True)
    dup.write_bytes(b"same content")

    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    capsys.readouterr()

    from kb import hashing
    row = [r for r in rows(db_path) if r["doc_hash"] == hashing.sha256_file(real)[:16]]
    assert len(row) == 1
    assert row[0]["dir_path"] == "12-综合题库"
    assert row[0]["status"] == "pending_classify"
    assert row[0]["parent_dir"] == "12-综合题库"


def test_quarantine_scanned_first_cannot_steal_path(tmp_path, capsys):
    """ISSUE-01：隔离区目录先被 os.walk 遇到时，正式件仍必须占主记录。

    同一 SHA256 不能由"先扫到谁"决定身份；正式区优先级高于 99，
    且结果不随目录创建/遍历顺序变化。
    """
    root = tmp_path / "corpus"
    dup = root / "99-重复文件待删" / "12-综合题库" / "设计模式面试专题.md"
    dup.parent.mkdir(parents=True)
    dup.write_bytes(b"same content")
    real = root / "12-综合题库" / "设计模式面试专题.md"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"same content")

    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["added"] == 1
    assert summary["actions"]["duplicate"] >= 1
    row = rows(db_path)
    assert len(row) == 1
    assert row[0]["dir_path"] == "12-综合题库"
    assert row[0]["status"] == "pending_classify"


def test_move_into_quarantine_flips_status(tmp_path, capsys):
    """过时件清理：正式区记录被移进 99- 区后，路径要改、状态要转 quarantined、不再进清单。"""
    root = tmp_path / "corpus"
    src = root / "05-Redis与缓存" / "memcached面试专题.pdf"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"%PDF old topic")
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    capsys.readouterr()

    dest_dir = root / "99-重复文件待删" / "05-Redis与缓存"
    dest_dir.mkdir(parents=True)
    src.rename(dest_dir / "memcached面试专题.pdf")

    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["to_quarantine"] == 1
    assert summary["actions"].get("moved", 0) == 0

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT dir_path, status FROM source_documents WHERE file_name='memcached面试专题.pdf'").fetchone())
    in_queue = conn.execute("SELECT COUNT(*) FROM ingest_queue WHERE file_name='memcached面试专题.pdf'").fetchone()[0]
    conn.close()
    assert row["status"] == "quarantined"
    assert row["dir_path"] == "99-重复文件待删/05-Redis与缓存"
    assert in_queue == 0


def test_derived_tree_never_becomes_source(tmp_path, capsys):
    """99 区里镜像的 20-题库MD 派生件不能当新源登记（否则过时件清理会把派生 md 变成行）。"""
    root = tmp_path / "corpus"
    derived = root / "99-重复文件待删" / "20-题库MD" / "题库" / "Redis" / "memcached面试专题.md"
    derived.parent.mkdir(parents=True)
    derived.write_text("# 派生件", encoding="utf-8")
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    capsys.readouterr()
    conn = sqlite3.connect(str(db_path))
    total = conn.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0]
    conn.close()
    assert total == 0


def test_subdir_scan_keeps_corpus_prefix(tmp_path, capsys, monkeypatch):
    """只扫收件箱时也要登记 31-收件箱/ 前缀。

    否则 dir_path 丢掉前缀，folder_rules 的 31-收件箱/面经/** 结构位规则永远失配
    → 整批 771 件被判未分类（本轮实际踩过的坑）。
    """
    root = tmp_path / "corpus"
    inbox = root / "31-收件箱" / "面经"
    inbox.mkdir(parents=True)
    (inbox / "阿里面经.pdf").write_bytes(b"%PDF-1.4 alibaba mianjing")

    from kb import config
    monkeypatch.setattr(config, "CORPUS_ROOT", root)

    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root / "31-收件箱"), "--db", str(db_path)]) == 0
    capsys.readouterr()
    row = rows(db_path)[0]
    assert row["dir_path"] == "31-收件箱/面经"
    assert row["parent_dir"] == "面经"


def test_content_only_in_quarantine_is_revived_not_duplicate(corpus, tmp_path, capsys):
    """99 区里的副本只是待删副本；正式区再见到同内容时，内容必须回正式区重新分类，
    不能一律判 duplicate（否则"库里只有隔离副本"的件既不入库也不留痕）。"""
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(corpus), "--db", str(db_path)])
    capsys.readouterr()
    # 正式区放进一份与 99 区旧件同内容、同 hash 的文件
    (corpus / "12-综合题库" / "旧件副本.pdf").write_bytes(b"%PDF-1.4 old dup")
    main(["--root", str(corpus), "--db", str(db_path)])
    summary = json.loads(capsys.readouterr().out)

    assert summary["actions"]["revived"] == 1
    row = [r for r in rows(db_path) if r["file_name"] == "旧件副本.pdf"][0]
    assert row["status"] == "pending_classify"
    assert row["src_path"].endswith("旧件副本.pdf")
    assert row["note"].startswith("revived_from:")
    # 回到 99 区那一侧的文件仍算重复，不会把路径与状态又改回去
    main(["--root", str(corpus), "--db", str(db_path)])
    again = json.loads(capsys.readouterr().out)
    assert again["actions"].get("revived", 0) == 0
    assert [r["status"] for r in rows(db_path)
            if r["file_name"] == "旧件副本.pdf"] == ["pending_classify"]


def test_absent_file_in_quarantine_stays_quarantined(corpus, tmp_path, capsys):
    """评审 2026-11-19 高风险#1：absent 记录的文件重新出现在 99 区，不能洗成 classified。"""
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(corpus), "--db", str(db_path)])
    capsys.readouterr()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE source_documents SET status='absent' WHERE file_name='旧件.pdf'")
    conn.commit()
    conn.close()

    assert main(["--root", str(corpus), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["to_quarantine"] == 1
    row = [r for r in rows(db_path) if r["file_name"] == "旧件.pdf"][0]
    assert row["status"] == "quarantined"
    assert row["dir_path"] == "99-重复文件待删"


def test_moved_copy_survives_original_path_overwrite(tmp_path, capsys):
    """评审 2026-11-19 高风险#2：先挪走、再在原路径放新版本，旧记录必须跟到新路径，
    不能被退役成 superseded 而从所有清单里消失。"""
    root = tmp_path / "corpus"
    a = root / "02-JVM" / "x.pdf"
    b = root / "12-综合题库" / "x.pdf"
    a.parent.mkdir(parents=True)
    b.parent.mkdir(parents=True)
    a.write_bytes(b"%PDF-1.4 version 1")
    db_path = tmp_path / "kb.sqlite"
    main(["--root", str(root), "--db", str(db_path)])
    capsys.readouterr()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE source_documents SET status='classified'")
    conn.commit()
    conn.close()

    a.rename(b)                              # 旧内容挪到另一目录
    a.write_bytes(b"%PDF-1.4 version 2")     # 原路径放新版本
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"].get("ghost_retired", 0) == 0

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    data = conn.execute("SELECT status, src_path, sha256 FROM source_documents").fetchall()
    conn.close()
    old = [r for r in data if r["sha256"] == __import__("kb.hashing").hashing.sha256_file(b)]
    assert old and old[0]["status"] == "classified" and old[0]["src_path"].endswith("12-综合题库\\x.pdf")


def test_dry_run_duplicate_count_matches_real_run(tmp_path, capsys):
    """评审 2026-11-19 中风险：同批内含重复时，dry-run 与真实运行的 duplicate 数一致。"""
    root = tmp_path / "corpus"
    (root / "02-JVM").mkdir(parents=True)
    (root / "02-JVM" / "a.pdf").write_bytes(b"same bytes")
    (root / "02-JVM" / "b.pdf").write_bytes(b"same bytes")
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    capsys.readouterr()

    assert main(["--root", str(root), "--db", str(db_path), "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)["actions"]
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    real = json.loads(capsys.readouterr().out)["actions"]
    assert dry.get("duplicate", 0) == real.get("duplicate", 0) == 2


def test_junction_inside_corpus_is_not_walked(tmp_path, capsys):
    """评审 2026-11-19 中风险：指向语料内部的 junction 不能让同一文件重复注册。"""
    import subprocess
    import sys
    if sys.platform != "win32":
        pytest.skip("junction 仅 Windows")
    root = tmp_path / "corpus"
    d = root / "02-JVM"
    d.mkdir(parents=True)
    f = d / "a.pdf"
    f.write_bytes(b"junction target content")
    link = root / "02-JVM-link"
    # encoding 必给：cmd 输出是 cp936，text=True 默认按 locale/utf-8 解码会在读线程抛
    # UnicodeDecodeError（2026-12-10 评审 C7 同类，实测 3 条 PytestUnhandledThreadExceptionWarning）。
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(d)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        pytest.skip(f"无法创建 junction: {r.stderr}")
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["added"] == 1
    assert len(rows(db_path)) == 1


# ---------------- T11：分块提交 + 批次状态 ----------------
def _batch(db_path: Path) -> sqlite3.Row:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM batches").fetchone()
    conn.close()
    return row


def test_batch_row_tracks_completed_state_and_counts(corpus, tmp_path, capsys):
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(corpus), "--db", str(db_path)]) == 0
    b = _batch(db_path)
    assert b["state"] == "completed"
    assert b["added"] == 2 and b["quarantined"] == 1
    assert b["updated_at"]


def test_crash_midway_keeps_committed_chunk_and_marks_batch_failed(corpus, tmp_path,
                                                                   monkeypatch, capsys):
    """分块提交：第 N 件炸掉后，前面已 commit 的行可查，批次显式标 failed（可重扫续）。"""
    db_path = tmp_path / "kb.sqlite"
    monkeypatch.setattr(intake, "CHUNK_SIZE", 2)
    real = intake.hashing.sha256_file_sized
    calls = {"n": 0}

    def boom(path):
        calls["n"] += 1
        if calls["n"] >= 3:
            raise RuntimeError("注入中断")
        return real(path)

    monkeypatch.setattr(intake.hashing, "sha256_file_sized", boom)
    assert main(["--root", str(corpus), "--db", str(db_path)]) == 3
    capsys.readouterr()
    assert len(rows(db_path)) == 2                 # 第 1-2 件已提交，没被整批回滚
    b = _batch(db_path)
    assert b["state"] == "failed"
    assert "注入中断" in (b["note"] or "")

    monkeypatch.setattr(intake.hashing, "sha256_file_sized", real)
    assert main(["--root", str(corpus), "--db", str(db_path)]) == 0
    assert len(rows(db_path)) == 3                 # 重扫按 hash 幂等续上


def test_intake_refuses_when_another_writer_holds_lock(corpus, tmp_path, capsys):
    db_path = tmp_path / "kb.sqlite"
    with wlock.write_lock("kb", tool="batch_label", build_dir=db_path.parent):
        assert main(["--root", str(corpus), "--db", str(db_path)]) == 2
    err = capsys.readouterr().err
    assert "batch_label" in err and "ABORT" in err
    assert not db_path.exists()                    # 拿不到锁就不建库


def test_short_hash_collision_fails_batch_and_keeps_both_paths(tmp_path, monkeypatch, capsys):
    """D-29：不同完整 SHA256 撞同一 16 位短指纹 → 不登记 duplicate、不覆盖旧行、整批失败。"""
    root = tmp_path / "corpus"
    a = root / "02-JVM" / "a.pdf"
    b = root / "02-JVM" / "b.pdf"
    a.parent.mkdir(parents=True)
    a.write_bytes(b"content-a")

    full_a = "a" * 16 + "0" * 48
    full_b = "a" * 16 + "1" * 48

    def fake(p):
        digest = full_b if Path(p).name == "b.pdf" else full_a
        return digest, Path(p).stat().st_size

    monkeypatch.setattr(intake.hashing, "sha256_file_sized", fake)
    db_path = tmp_path / "kb.sqlite"
    assert main(["--root", str(root), "--db", str(db_path)]) == 0
    capsys.readouterr()

    b.write_bytes(b"content-b")                 # 同一短指纹，不同完整 SHA256
    assert main(["--root", str(root), "--db", str(db_path)]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["actions"]["hash_collision"] == 1
    assert len(summary["hash_collisions"]) == 1
    hit = summary["hash_collisions"][0]
    assert hit["new_path"].endswith("b.pdf")
    assert hit["old_path"].endswith("a.pdf")
    assert hit["new_sha256"] == full_b and hit["old_sha256"] == full_a
    assert summary["collision_report"] and Path(summary["collision_report"]).exists()

    data = rows(db_path)
    assert len(data) == 1 and data[0]["file_name"] == "a.pdf"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    batch = conn.execute("SELECT state, note FROM batches WHERE batch_id=?",
                         (summary["batch"],)).fetchone()
    conn.close()
    assert batch["state"] == "failed" and "hash_collision=1" in (batch["note"] or "")


# ---------- 第六轮审查回归（候选 R6-4/5/15） ----------

def _seed_doc(conn, **kw):
    cols = dict(doc_hash="0123456789abcdef", sha256="a" * 64, file_name="b.pdf",
                ext=".pdf", size_bytes=10, src_path="a/b.pdf", dir_path="a",
                status="classified", batch_id="t", first_seen_at="now",
                last_seen_at="now")
    cols.update(kw)
    conn.execute("INSERT INTO source_documents (" + ", ".join(cols) + ") VALUES (" +
                 ", ".join("?" * len(cols)) + ")", tuple(cols.values()))
    conn.commit()


def test_decide_suffix_shortcut_removed(tmp_path):
    """R6-4：登记路径已失效、新 rel 恰好是旧路径真后缀时，不得借 endswith 捷径误判 duplicate。"""
    from mianjing_kb.kb import db as kbdb
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    _seed_doc(conn, src_path=str(tmp_path / "gone" / "b.pdf"))   # 该路径实际不存在
    action, _st = intake.decide(conn, "0123456789abcdef", "b.pdf", "b.pdf",
                                sha256="a" * 64)
    conn.close()
    assert action == "moved"


def test_decide_resurrected_noncontent_stays_rejected(tmp_path):
    """R6-5：category='非内容' 的驳回件删除后重现 → 仍是 rejected，不能洗成 classified 进抽题池。"""
    from mianjing_kb.kb import db as kbdb, status
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    _seed_doc(conn, status=status.ABSENT, category="非内容")
    action, st = intake.decide(conn, "0123456789abcdef", "a/b.pdf", "b.pdf")
    conn.close()
    assert (action, st) == ("resurrected", status.REJECTED)


def test_iter_files_safe_join_validates_against_scan_base(tmp_path, monkeypatch):
    """R6-15：rel 相对 scan_base（语料根）计算，safe_join 必须校验同一基准；
    旧实现拿子扫描根再叠一遍，校验的是不存在的路径，恒过。"""
    from mianjing_kb.kb import config
    corpus = tmp_path / "corpus"
    root = corpus / "11-面经与真题"
    (root / "02").mkdir(parents=True)
    (root / "02" / "a.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    seen = []
    real = intake.paths.safe_join

    def spy(base, rel, **kw):
        seen.append(Path(base))
        return real(base, rel, **kw)

    monkeypatch.setattr(intake.paths, "safe_join", spy)
    files = list(intake.iter_files(root, all_exts=True))
    assert files
    assert seen and all(b == corpus for b in seen)
