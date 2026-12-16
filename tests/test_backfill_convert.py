# -*- coding: utf-8 -*-
"""backfill_convert 回归（第六轮审查 R6-23/24）：
续跑不得删除上一次崩溃留下的唯一备份；转换日志必须原子落盘。"""
import json
import threading
from pathlib import Path

import pytest

from mianjing_kb import backfill_convert as bc


@pytest.fixture()
def benv(tmp_path, monkeypatch):
    build = tmp_path / "build"
    md = tmp_path / "md"
    build.mkdir()
    md.mkdir()
    monkeypatch.setattr(bc, "BUILD", build)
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
    旧实现续跑遇同名 bak 直接 unlink，原件彻底丢失。修复：找不冲突落点，禁删旧备份。
    2026-12-16：备份必须落在 MD_ROOT 之外的 backfill_md_backup，不能污染 20-题库MD。"""
    md, entry, build = benv["md"], benv["entry"], benv["build"]
    monkeypatch.setattr(bc, "_run_one", _fail_one)
    tgt = bc._target_md(entry)
    tgt.parent.mkdir(parents=True, exist_ok=True)
    assert not tgt.is_relative_to(build / "backfill_md_backup")
    tgt.write_text("本次待收走的旧产物", encoding="utf-8")
    old_bak = build / "backfill_md_backup" / tgt.relative_to(md)
    new_bak = old_bak.with_name(f"{old_bak.stem}__pre1{old_bak.suffix}")
    old_bak = old_bak.with_name(f"{old_bak.stem}__pre{old_bak.suffix}")
    old_bak.parent.mkdir(parents=True, exist_ok=True)
    old_bak.write_text("上次崩溃留下的唯一原件备份", encoding="utf-8")
    bc.convert(limit=1)                                  # 跑完不抛
    capsys.readouterr()
    assert old_bak.read_text(encoding="utf-8") == "上次崩溃留下的唯一原件备份"
    moved = [p for p in tgt.parent.glob("*__pre*")]
    assert moved == []                                   # 不再把备份留在 20-题库MD
    assert new_bak.read_text(encoding="utf-8") == "本次待收走的旧产物"


def test_convert_skips_when_backup_fails(benv, monkeypatch, capsys):
    """旧 MD 备份失败时必须跳过该件，不能让转换器覆盖唯一旧产物。"""
    entry = benv["entry"]
    tgt = bc._target_md(entry)
    tgt.parent.mkdir(parents=True, exist_ok=True)
    tgt.write_text("唯一旧产物", encoding="utf-8")
    monkeypatch.setattr(bc, "_backup_old_md", lambda _t: None)

    def boom(_e, extractor="pymupdf4llm"):
        raise AssertionError("备份失败后不应再调用转换器")

    monkeypatch.setattr(bc, "_run_one", boom)
    bc.convert(limit=1)
    capsys.readouterr()
    assert tgt.read_text(encoding="utf-8") == "唯一旧产物"
    log = json.loads((benv["build"] / "backfill_convert_log.json").read_text(encoding="utf-8"))
    assert log and log[0]["ok"] is False and "备份失败" in log[0]["err"]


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


# ---------- 评审 T58 / T59 回归 ----------

def test_write_actions_refuse_when_kb_lock_held(tmp_path, monkeypatch, capsys):
    """T58：--convert/--rehash/--merge-ocr 必须持 kb 写锁；别人持锁时拒跑。

    修复前全链路不持锁，与持锁的 reconvert 抢同一 MD_ROOT 与 CONVERT_LOG 断点文件。
    """
    from mianjing_kb import backfill_convert as bc
    from mianjing_kb.kb import wlock

    build = tmp_path / "build"
    build.mkdir()
    monkeypatch.setattr(bc.config, "BUILD_DIR", build)
    monkeypatch.setattr(bc.config, "DB_PATH", build / "kb.sqlite")
    called = []
    monkeypatch.setattr(bc, "convert", lambda *a, **k: called.append("convert"))

    with wlock.write_lock("kb", tool="intake", build_dir=build):
        pass
    # T105 之后同线程可重入，必须换另一个线程持锁才能验证"别人持锁就拒跑"
    ready, release = threading.Event(), threading.Event()

    def _hold():
        with wlock.write_lock("kb", tool="intake", build_dir=build):
            ready.set()
            release.wait(10)

    thread = threading.Thread(target=_hold, daemon=True)
    thread.start()
    try:
        assert ready.wait(8)
        assert bc.main(["--convert"]) == 2
    finally:
        release.set()
        thread.join(8)
    assert called == []                      # 修复前直接开跑
    assert "ABORT" in capsys.readouterr().err


def test_merge_ocr_skips_empty_and_low_cjk_text(tmp_path, monkeypatch):
    """T59：空/低 CJK 的 OCR 文本不得落 md。

    修复前只看文件名存在就落盘：空文本写成 md 后，下一轮 build_plan 判 has_md=True
    永久跳过，缺口被静默固化成"已覆盖"，G1/G2 再也看不到。
    """
    from mianjing_kb import backfill_convert as bc

    build = tmp_path / "build"
    ocr_root = build / "ocr_text"
    ocr_root.mkdir(parents=True)
    (ocr_root / "a.pdf.txt").write_text("", encoding="utf-8")                    # 空
    (ocr_root / "b.pdf.txt").write_text("==== page 1 ====", encoding="utf-8")   # 低 CJK
    md_root = tmp_path / "20-题库MD"
    md_root.mkdir()
    monkeypatch.setattr(bc, "BUILD", build)
    monkeypatch.setattr(bc, "MD_ROOT", md_root)
    monkeypatch.setattr(bc, "CORPUS", tmp_path / "corpus")
    monkeypatch.setattr(bc, "PLAN_FILE", build / "backfill_plan.json")

    bc.merge_ocr()
    assert list(md_root.rglob("*.md")) == []   # 修复前会落出两份 md

# ---------- 评审 T81 回归 ----------

def test_merge_ocr_reports_skip_by_reason(tmp_path, monkeypatch, capsys):
    """T81：跳过原因必须分桶（缺侧车 / 空 / 低 CJK / 已有 md）。

    修复前 `{"new_md","skipped"}` 分不清"缺侧车"与"已有 md"：历史 OCR 文本缺
    `.txt.meta.json` 时会被永久静默跳过，而 merge_ocr 是它们唯一的补录通道。
    """
    from mianjing_kb import backfill_convert as bc

    build = tmp_path / "build"
    ocr_root = build / "ocr_text"
    ocr_root.mkdir(parents=True)
    corpus = tmp_path / "corpus"
    (corpus / "02-Java").mkdir(parents=True)
    (corpus / "02-Java" / "甲.pdf").write_bytes(b"%PDF-1.4 fake")
    (ocr_root / "02-Java").mkdir()
    (ocr_root / "02-Java" / "甲.pdf.txt").write_text("甲" * 40, encoding="utf-8")   # 有正文、无侧车
    (ocr_root / "b.pdf.txt").write_text("", encoding="utf-8")                      # 空
    (ocr_root / "c.pdf.txt").write_text("==== page 1 ====", encoding="utf-8")      # 低 CJK
    md_root = tmp_path / "20-题库MD"
    md_root.mkdir()
    monkeypatch.setattr(bc, "BUILD", build)
    monkeypatch.setattr(bc, "MD_ROOT", md_root)
    monkeypatch.setattr(bc, "CORPUS", corpus)
    monkeypatch.setattr(bc, "PLAN_FILE", build / "backfill_plan.json")

    res = bc.merge_ocr()
    assert res["new_md"] == 0
    assert res["skip_by_reason"]["no_sidecar"] == 1
    assert res["skip_by_reason"]["empty"] == 1
    assert res["skip_by_reason"]["lowcjk"] == 1
    assert "no_sidecar" in capsys.readouterr().out
    assert list(md_root.rglob("*.md")) == []


def test_merge_ocr_aborts_on_relative_root(tmp_path, monkeypatch, capsys):
    """T81：根不是绝对路径必须 fail-fast（退出 2）。

    修复前 `safe_join` 会落到 cwd，而"源件缺失"又走 `except UnsafePath` 降级，
    等于完整性校验在错配置下整体失效，还会把脏产物写进 cwd。
    """
    from mianjing_kb import backfill_convert as bc

    build = tmp_path / "build"
    (build / "ocr_text").mkdir(parents=True)
    monkeypatch.setattr(bc, "BUILD", build)
    monkeypatch.setattr(bc, "MD_ROOT", Path("20-题库MD"))          # 相对根
    monkeypatch.setattr(bc, "CORPUS", tmp_path / "corpus")
    monkeypatch.setattr(bc.config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(bc.config, "BUILD_DIR", build)

    assert bc.merge_ocr() is None
    assert bc.main(["--merge-ocr"]) == 2
    assert "ABORT" in capsys.readouterr().err

def test_merge_ocr_allow_unverified_is_explicit(tmp_path, monkeypatch):
    """T81②：缺侧车默认 fail-closed；显式开启才放行，并单独计 unverified。

    这样"历史 OCR 件能不能补录"不再是一个必须拍板的口径取舍——两种行为都在，
    由命令行显式选择，且放行的那批始终有独立计数可查。
    """
    from mianjing_kb import backfill_convert as bc

    build = tmp_path / "build"
    ocr_root = build / "ocr_text"
    ocr_root.mkdir(parents=True)
    corpus = tmp_path / "corpus"
    (corpus / "02-Java").mkdir(parents=True)
    (corpus / "02-Java" / "甲.pdf").write_bytes(b"%PDF-1.4 fake")
    (ocr_root / "02-Java").mkdir()
    (ocr_root / "02-Java" / "甲.pdf.txt").write_text("甲" * 40, encoding="utf-8")   # 有正文、无侧车
    md_root = tmp_path / "20-题库MD"
    md_root.mkdir()
    monkeypatch.setattr(bc, "BUILD", build)
    monkeypatch.setattr(bc, "MD_ROOT", md_root)
    monkeypatch.setattr(bc, "CORPUS", corpus)
    monkeypatch.setattr(bc, "PLAN_FILE", build / "backfill_plan.json")

    off = bc.merge_ocr()
    assert off["new_md"] == 0 and off["skip_by_reason"]["no_sidecar"] == 1
    assert off["skip_by_reason"]["unverified"] == 0
    assert list(md_root.rglob("*.md")) == []

    on = bc.merge_ocr(allow_unverified=True)
    assert on["new_md"] == 1 and on["skip_by_reason"]["unverified"] == 1
    assert on["skip_by_reason"]["no_sidecar"] == 0
    made = list(md_root.rglob("*.md"))
    assert len(made) == 1 and made[0].read_text(encoding="utf-8") == "甲" * 40
