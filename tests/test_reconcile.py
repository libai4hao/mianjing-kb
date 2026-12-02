# -*- coding: utf-8 -*-
"""reconcile 对账口径（第六轮审查回归 R6-19）：
不同目录同名源不得互相掩盖缺件归因；台账按 (dir_path, file_name) 匹配，同名不串账。"""
import json

from mianjing_kb import reconcile
from mianjing_kb.kb import config, db as kbdb


def _setup(tmp_path, monkeypatch, log_rows, sd_rows):
    build = tmp_path / "build"
    md = tmp_path / "md"
    corpus = tmp_path / "corpus"
    for p in (build, md, corpus):
        p.mkdir(parents=True)
    (build / "convert_log.json").write_text(json.dumps(log_rows, ensure_ascii=False),
                                            encoding="utf-8")
    monkeypatch.setattr(reconcile, "BUILD", build)
    monkeypatch.setattr(reconcile, "MD_ROOT", md)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    conn = kbdb.connect(build / "kb.sqlite")
    for dir_path, name, st, note in sd_rows:
        src = corpus / dir_path / name
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"%PDF-1.4 fake")
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
            "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"{dir_path}{name}"[:16].ljust(16, "0"), name + "0" * 48, name, ".pdf", 1,
             f"{dir_path}/{name}", dir_path, st, "t", "now", "now", note))
    conn.commit()
    conn.close()
    return md, corpus


def test_same_stem_different_dirs_not_masking(tmp_path, monkeypatch, capsys):
    """a/同题.pdf 有 md、b/同题.pdf 缺件：b 不得因 a 的 md 被归因成"输出在别处"，
    应落回台账判 superseded。"""
    log = [{"rel": "a/同题.pdf", "ok": True, "category": "题库", "topic": "T1"},
           {"rel": "b/同题.pdf", "ok": True, "category": "题库", "topic": "T2"}]
    sd = [("a", "同题.pdf", "classified", ""), ("b", "同题.pdf", "superseded", "乱码替换")]
    md, _corpus = _setup(tmp_path, monkeypatch, log, sd)
    got = md / "题库" / "T1" / "同题.md"
    got.parent.mkdir(parents=True)
    got.write_text("正文", encoding="utf-8")
    assert reconcile.main() == 0
    capsys.readouterr()
    out = json.loads((md.parent / "build" / "reconcile_p12.json").read_text(encoding="utf-8"))
    missing = {m["rel"]: m["reason"] for m in out["missing"]}
    assert set(missing) == {"b/同题.pdf"}
    assert "superseded" in missing["b/同题.pdf"]


def test_ledger_matches_by_dir_and_name(tmp_path, monkeypatch, capsys):
    """同名 x.pdf 两条台账（a 已退役 / b 在册）：a 行必须按 (dir,file_name) 取到自己，
    不被后写的 b 行覆盖归因。"""
    log = [{"rel": "a/x.pdf", "ok": True, "category": "题库", "topic": "T1"}]
    sd = [("a", "x.pdf", "superseded", "V1.1 乱码替换"), ("b", "x.pdf", "classified", "")]
    md, _corpus = _setup(tmp_path, monkeypatch, log, sd)
    assert reconcile.main() == 0
    capsys.readouterr()
    out = json.loads((md.parent / "build" / "reconcile_p12.json").read_text(encoding="utf-8"))
    missing = {m["rel"]: m["reason"] for m in out["missing"]}
    assert "源件退役 superseded" in missing["a/x.pdf"]
    assert "V1.1" in missing["a/x.pdf"]


def test_unique_stem_hit_still_maps_to_other_topic(tmp_path, monkeypatch, capsys):
    """守卫生效：stem 全局唯一时的挪目录归因不能被收紧误伤。"""
    log = [{"rel": "a/独题.pdf", "ok": True, "category": "题库", "topic": "T1"}]
    sd = [("a", "独题.pdf", "classified", "")]
    md, _corpus = _setup(tmp_path, monkeypatch, log, sd)
    got = md / "题库" / "T2" / "独题.md"
    got.parent.mkdir(parents=True)
    got.write_text("正文", encoding="utf-8")
    assert reconcile.main() == 0
    capsys.readouterr()
    out = json.loads((md.parent / "build" / "reconcile_p12.json").read_text(encoding="utf-8"))
    missing = {m["rel"]: m["reason"] for m in out["missing"]}
    assert "输出在别的主题目录" in missing["a/独题.pdf"]
