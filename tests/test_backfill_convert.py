# -*- coding: utf-8 -*-
"""backfill_convert 回归（第六轮审查 R6-23/24）：
续跑不得删除上一次崩溃留下的唯一备份；转换日志必须原子落盘。"""
import json
from pathlib import Path

import pytest

from mianjing_kb import backfill_convert as bc


@pytest.fixture()
def benv(tmp_path, monkeypatch):
    build = tmp_path / "build"
    md = tmp_path / "md"
    build.mkdir()
    md.mkdir()
    monkeypatch.setattr(bc, "MD_ROOT", md)
    monkeypatch.setattr(bc, "PLAN_FILE", build / "backfill_a.json")
    monkeypatch.setattr(bc, "CONVERT_LOG", build / "backfill_convert_log.json")
    monkeypatch.setattr(bc, "OCR_LIST_FILE", build / "ocr_needed.json")
    entry = {"rel": "02-Java/甲.pdf", "doc_hash": "a1b2c3d4" + "0" * 24, "title": "甲.pdf",
             "ext": ".pdf", "category": "题库", "topic": "Java"}
    (build / "backfill_a.json").write_text(
        json.dumps({"plan": [entry]}, ensure_ascii=False), encoding="utf-8")
    return {"build": build, "md": md, "entry": entry}


def _fail_one(entry, extractor="pymupdf4llm"):
    return {"rel": entry["rel"], "ok": False, "err": "模拟转换崩溃", "extractor": "none"}


def test_convert_never_unlinks_previous_pre_backup(benv, monkeypatch, capsys):
    """R6-23：上次在"旧 md 改名收走"后、写出新 md 前崩溃——bak 是原件唯一备份。
    旧实现续跑遇同名 bak 直接 unlink，原件彻底丢失。修复：找不冲突落点，禁删旧备份。"""
    md, entry = benv["md"], benv["entry"]
    monkeypatch.setattr(bc, "_run_one", _fail_one)
    tgt = bc._target_md(entry)
    tgt.parent.mkdir(parents=True, exist_ok=True)
    assert tgt.parent.parent == md or tgt.is_relative_to(md)   # 落点必须仍在 md 根内
    tgt.write_text("本次待收走的旧产物", encoding="utf-8")
    bak = tgt.with_name(f"{tgt.stem}__pre{tgt.suffix}")
    bak.write_text("上次崩溃留下的唯一原件备份", encoding="utf-8")
    bc.convert(limit=1)                                  # 跑完不抛
    capsys.readouterr()
    assert bak.read_text(encoding="utf-8") == "上次崩溃留下的唯一原件备份"
    moved = [p for p in tgt.parent.glob("*__pre*") if p != bak]
    assert any(p.read_text(encoding="utf-8") == "本次待收走的旧产物" for p in moved)


def test_convert_log_written_atomically(benv, monkeypatch, capsys):
    """R6-24：每件截断重写 CONVERT_LOG——半途崩溃留截断 JSON，下次 json.loads 直接
    断点续跑瘫痪。同仓已有 kb.atomic.atomic_write_text，日志与 OCR 清单都须走原子写。"""
    from mianjing_kb.kb import atomic as kbatomic
    monkeypatch.setattr(bc, "_run_one", _fail_one)
    calls = []
    real = kbatomic.atomic_write_text

    def spy(p, text, **kw):
        calls.append(Path(p))
        return real(p, text, **kw)

    monkeypatch.setattr(kbatomic, "atomic_write_text", spy)
    bc.convert(limit=1)
    capsys.readouterr()
    assert benv["build"] / "backfill_convert_log.json" in calls
    assert (benv["build"] / "backfill_convert_log.json") in calls or \
        benv["build"] / "ocr_needed.json" in calls
    log = json.loads((benv["build"] / "backfill_convert_log.json").read_text(encoding="utf-8"))
    assert log and log[0]["rel"] == "02-Java/甲.pdf"


def test_merge_ocr_skips_existing_metachar_stem_md(benv, monkeypatch, capsys):
    """R6-35：stem 含 [ ] 时 rglob 模式被当字符类，"同 stem 已有 md 就跳过"失效，
    OCR 文本会直接覆盖无法归属的同名正式 md。修复：glob.escape 后再判存在。"""
    build, md = benv["build"], benv["md"]
    monkeypatch.setattr(bc, "BUILD", build)
    monkeypatch.setattr(bc, "CORPUS", build.parent / "no-corpus")
    ocr_txt = build / "ocr_text" / "03-系统" / "疑难[高频].pdf.txt"
    ocr_txt.parent.mkdir(parents=True)
    ocr_txt.write_text("OCR 识别出的全文", encoding="utf-8")
    orig = md / "题库" / "综合"
    orig.mkdir(parents=True)
    (orig / "疑难[高频].md").write_text("正式题库原文，不得被覆盖", encoding="utf-8")
    bc.merge_ocr()
    out = capsys.readouterr().out
    assert (orig / "疑难[高频].md").read_text(encoding="utf-8") == "正式题库原文，不得被覆盖"
    assert '"new_md": 0' in out
