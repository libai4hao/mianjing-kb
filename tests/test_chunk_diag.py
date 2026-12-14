# -*- coding: utf-8 -*-
"""切题诊断 CLI（docs/61 T42）：离线部分的自检。"""
import sqlite3

import pytest

from mianjing_kb import chunk_diag as D


def test_norm_key_strips_space_and_case():
    assert D.norm_key("  What  Is\tJVM？ ") == "whatisjvm？"


def test_audit_items_counts_weak_and_tail():
    items = [
        {"q": "什么是 JVM 的类加载？", "a": "分五步。", "conf": "high", "qtype": "八股"},
        {"q": "目录", "a": "", "conf": "low", "qtype": "八股"},
    ]
    rows, f = D.audit_items(items, {"什么是jvm的类加载？"})
    assert f["weak"] == 1 and f["a_empty"] == 1
    assert rows[0]["new_only"] is False and rows[1]["new_only"] is True


def test_self_check_passes():
    assert D.cmd_self_check(None) == 0


def test_cli_parses_subcommands():
    ap = D.build_parser()
    ns = ap.parse_args(["diag", "--kb", "k.db", "--corpus", "md", "--tag", "x"])
    assert ns.cmd == "diag" and ns.tag == "x" and callable(ns.func)
    ns = ap.parse_args(["ablate", "--kb", "k.db", "--corpus", "md", "--rules", "标题探针"])
    assert ns.rules == "标题探针"


# ---- regress-diff 必须把丢题/新增弱题变成非零退出码 ----

MD = "1. 什么是 JVM？\n\n虚拟机。\n"


class _SameAsCurrent:
    @staticmethod
    def chunk_v2(text):
        return D.C.chunk_v2(text)


class _LosesQuestion:
    @staticmethod
    def chunk_v2(text):
        return {"items": [{"q": "什么是 JVM？", "a": "虚拟机。"},
                          {"q": "说说 GC？", "a": "垃圾回收。"}]}


def _args(tmp_path):
    import types
    return types.SimpleNamespace(out=str(tmp_path), baseline_rev=None, baseline_file=None)


def test_regress_diff_nonzero_on_lost_question(tmp_path, monkeypatch, capsys):
    """基线有而当前没有的题 = 丢题，必须退出码 1（否则脚本/CI 拿不到失败信号）。"""
    monkeypatch.setattr(D, "load_baseline_chunker", lambda a: _LosesQuestion)
    monkeypatch.setattr(D, "iter_docs", lambda a, stats=None: [("h1", "a.md", MD, [])])
    assert D.cmd_regress_diff(_args(tmp_path)) == 1
    assert '"lost": 1' in capsys.readouterr().out


def test_regress_diff_zero_when_identical(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "load_baseline_chunker", lambda a: _SameAsCurrent)
    monkeypatch.setattr(D, "iter_docs", lambda a, stats=None: [("h1", "a.md", MD, [])])
    assert D.cmd_regress_diff(_args(tmp_path)) == 0


# ---- ablate：阶段 2 规则补齐后，消融必须跑得完、且把改过的属性全部还原 ----

STAGE2_RULES = ("判断词表", "答案首行保护", "答案二次切分", "题干续行回接",
                "续行判定", "同题去重")


def _ablate_args(tmp_path, rules=""):
    import types
    return types.SimpleNamespace(out=str(tmp_path), rules=rules, limit=5)


def test_ablate_covers_stage2_rules():
    for name in STAGE2_RULES:
        assert name in D.RULES
    assert set(D._SAVED) >= {"JUDGE_ANSWERS", "_looks_like_answer_head", "_split_answers",
                             "_reclaim_stem_continuation", "_is_stem_continuation",
                             "_DEDUP_ENABLED"}


def test_ablate_restores_every_saved_attribute(tmp_path, monkeypatch):
    """消融是"临时替换成永不命中"：跑完必须还原，否则后续诊断会被污染。"""
    monkeypatch.setattr(D, "iter_docs", lambda a, stats=None: [("h1", "a.md", MD, [])])
    before = {k: getattr(D.C, k) for k in D._SAVED}
    assert D.cmd_ablate(_ablate_args(tmp_path)) == 0
    for k, v in before.items():
        assert getattr(D.C, k) is v or getattr(D.C, k) == v, k
    assert D.C._DEDUP_ENABLED is True


def test_dedup_toggle_keeps_duplicates_when_disabled():
    """同题去重开关：关闭后重复题干都保留（消融入口用），默认必须开启。"""
    dup = "## 1. 什么是 JVM？\n分五步。\n\n## 2. 什么是 JVM？\n分五步。\n"
    assert len(D.C.chunk_v2(dup)["items"]) == 1
    D.C._DEDUP_ENABLED = False
    try:
        assert len(D.C.chunk_v2(dup)["items"]) == 2
    finally:
        D.C._DEDUP_ENABLED = True


# ---- STRICT_READONLY：只读保证要实测，不能只信 URI ----

def _make_db(tmp_path):
    dbp = tmp_path / "kb.sqlite"
    c = sqlite3.connect(str(dbp))
    c.execute("CREATE TABLE t (x)")
    c.commit()
    c.close()
    return dbp


def test_strict_readonly_accepts_ro_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("MJKB_CHUNK_DIAG_STRICT_READONLY", "1")
    conn = D.open_ro(_make_db(tmp_path))          # 不抛即通过
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    conn.close()


def test_strict_readonly_rejects_writable_connection(tmp_path, monkeypatch):
    dbp = _make_db(tmp_path)
    monkeypatch.setattr(D.kbdb, "ro_uri", lambda p: str(p))   # 模拟"被改成可写打开"
    monkeypatch.setenv("MJKB_CHUNK_DIAG_STRICT_READONLY", "1")
    with pytest.raises(SystemExit):
        D.open_ro(dbp)
    # 探测表必须已回滚，不留痕
    c = sqlite3.connect(str(dbp))
    assert c.execute(
        "SELECT name FROM sqlite_master WHERE name='__strict_ro_probe__'").fetchall() == []
    c.close()


def test_open_ro_without_strict_env_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("MJKB_CHUNK_DIAG_STRICT_READONLY", raising=False)
    conn = D.open_ro(_make_db(tmp_path))
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    conn.close()


# ---------- 评审 T55 / T66 回归 ----------

def _ro(db):
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    return con


def _diag_env(tmp_path, monkeypatch, products):
    """最小 cmd_diag 环境：questions/document_products 两表 + 语料根。"""
    import types
    corpus = tmp_path / "corpus"
    (corpus / "20-题库MD").mkdir(parents=True)
    db = tmp_path / "kb.db"
    con = sqlite3.connect(str(db))
    con.executescript("CREATE TABLE questions(doc_hash TEXT, q_text TEXT);"
                      "CREATE TABLE document_products(doc_hash TEXT, md_rel TEXT);")
    for dh, rel in products:
        con.execute("INSERT INTO document_products VALUES(?,?)", (dh, rel))
    con.commit()
    con.close()
    monkeypatch.setattr(D, "open_ro", lambda _kb: _ro(db))
    args = types.SimpleNamespace(kb=str(db), corpus=str(corpus), out=str(tmp_path / "out"),
                                 tag="t", docs=None)
    return corpus, args


def test_cmd_diag_decodes_via_textio_and_counts_unresolved(tmp_path, monkeypatch):
    """T55：BOM/gb18030 件按生产口径解码；解析不到的文档计入 unresolved。

    修复前两处 `read_text(encoding="utf-8", errors="ignore")`：BOM 件首行留 U+FEFF
    （题号识别错位）、gb18030 件非 ASCII 字节被静默丢弃；缺件静默 continue，分母变小。
    """
    import json
    corpus, args = _diag_env(tmp_path, monkeypatch,
                             [("h1", "bom.md"), ("h2", "gb.md"), ("h3", "missing.md")])
    (corpus / "20-题库MD" / "bom.md").write_bytes(
        b"\xef\xbb\xbf" + "1. 什么是 JVM？\n\n虚拟机。\n".encode("utf-8"))
    (corpus / "20-题库MD" / "gb.md").write_bytes(
        "1. 什么是 GC？\n\n垃圾回收。\n".encode("gb18030"))
    gb_len = len("1. 什么是 GC？\n\n垃圾回收。\n")

    assert D.cmd_diag(args) == 0
    summary = json.loads((tmp_path / "out" / "summary-t.json").read_text(encoding="utf-8"))
    assert summary["docs"] == 2 and summary["unresolved"] == 1
    rows = json.loads((tmp_path / "out" / "docs-t.json").read_text(encoding="utf-8"))
    by_doc = {r["doc"]: r for r in rows}
    assert by_doc["bom.md"]["items"] >= 1      # 修复前 BOM 留在正文 → 首题识别错位
    assert by_doc["gb.md"]["chars"] == gb_len   # 修复前非 ASCII 被静默丢弃（只剩约 10 字符）


def test_missed_reads_structured_field_not_note_text(tmp_path, monkeypatch):
    """T66：missed 指标读 chunk_v2 的结构化字段，改 note 文案不再让它静默变 0。"""
    import json
    corpus, args = _diag_env(tmp_path, monkeypatch, [("h1", "a.md")])
    (corpus / "20-题库MD" / "a.md").write_text("1. 什么是 JVM？\n\n虚拟机。\n", encoding="utf-8")

    def fake_chunk_v2(_text):
        return {"items": [], "probe": [], "coverage": 1.0,
                "note": "文案已改（不再含漏题字样）",
                "missed": 7, "missed_chars": 3,
                "leftovers": [], "dropped_qnos": []}

    monkeypatch.setattr(D.C, "chunk_v2", fake_chunk_v2)
    assert D.cmd_diag(args) == 0
    rows = json.loads((tmp_path / "out" / "docs-t.json").read_text(encoding="utf-8"))
    assert rows[0]["missed"] == 7               # 修复前从 note 正则回捞 → 0


# ---------- 评审 T79 / T80 回归（诊断项，不改切题判据） ----------

def test_suspect_numbered_flags_t80_and_t79_shapes():
    """T79/T80：两级编号陈述句（子编号残渣）与小数+疑问词（丢小数前缀）单列可疑项；
    正常子题（`3.1 用过哪些数据类型？`）不报。"""
    text = ("### 2.1 假成功件与 OCR 排程之间有断层" + chr(10)
            + "3.14 什么是圆周率？" + chr(10)
            + "3.1 用过哪些数据类型？" + chr(10))
    got = D.suspect_numbered(text)
    whys = [g["why"] for g in got]
    assert any("T80" in w for w in whys)
    assert any("T79" in w for w in whys)
    assert not any("用过哪些数据类型" in g["text"] for g in got)


def test_missed_shapes_separates_real_misses_from_heading_noise():
    """T27 抽检结论（2026-12-14）：`missed` 计数把章节小标题也算进来了，必须按形态分桶。

    实测 45 篇 0 题文档的 125 处疑似漏题里 121 处是 `##` 小标题/答案正文，只有 4 处是真漏
    （`题048 …` 这种题集编号）。若只看 `missed` 数字，会得出"漏了一大片题"的错误结论。
    """
    lines = ["## 底层是一个数组", "题048 将字符串转换为整数", "什么是闭包？", "随便一句正文"]
    text = chr(10).join(lines)
    spans, pos = [], 0
    for ln in lines:
        spans.append([pos, pos + len(ln)])
        pos += len(ln) + 1
    got = D.missed_shapes(text, spans)
    assert got == {"heading": 1, "numbered_q": 1, "question_like": 1, "other": 1, "total": 4}
    # 题集编号要能认出"题003"紧跟中文（无空格）的写法，这是《剑指Offer精选题》的实际形态。
    assert got["numbered_q"] == 1


def test_qset_number_regex_accepts_common_forms():
    """`题048` / `第 48 题` / `Q12` 三种题集编号都要认；普通数字行不能被误认。"""
    for s in ("题048 将字符串转换为整数", "题003二维数组中的查找", "第 48 题 最长回文子串", "Q12 两数之和"):
        assert D.RE_QSET_NO.match(s), s
    for s in ("3.14 什么是圆周率", "2024 年面经", "# 一、基础"):
        assert not D.RE_QSET_NO.match(s), s


def test_cmd_diag_reports_suspect_numbered(tmp_path, monkeypatch):
    """T79/T80：cmd_diag 的 rows 与 summary 带上可疑项计数（供人工抽检）。"""
    import json
    corpus, args = _diag_env(tmp_path, monkeypatch, [("h1", "a.md")])
    (corpus / "20-题库MD" / "a.md").write_text(
        "### 2.1 假成功件与 OCR 排程之间有断层" + chr(10), encoding="utf-8")
    assert D.cmd_diag(args) == 0
    summary = json.loads((tmp_path / "out" / "summary-t.json").read_text(encoding="utf-8"))
    rows = json.loads((tmp_path / "out" / "docs-t.json").read_text(encoding="utf-8"))
    assert summary["suspect_numbered"] == 1
    assert rows[0]["suspect_numbered"][0]["why"].startswith("T80")
    # 收口项：summary 直接给出最需要看的文档，省得去 docs-*.json 里翻。
    assert summary["top_suspect"] == [{"doc": "a.md", "n": 1, "items": rows[0]["items"]}]


def test_iter_docs_counts_unresolved(monkeypatch, tmp_path):
    """T89：`resolve_md` 失败必须计入 `stats["unresolved"]`，不能静默缩小 docs 分母。

    T55 只修了 `cmd_diag`；`iter_docs`（recall / regress-diff / ablate 三个命令）仍在静默 continue。
    """
    class _Conn:
        def close(self):
            pass

    monkeypatch.setattr(D, "load_production",
                        lambda conn: ({}, [("h1", "a.md"), ("h2", "gone.md")]))
    monkeypatch.setattr(D, "open_ro", lambda p: _Conn())
    monkeypatch.setattr(D, "resolve_md",
                        lambda corpus, rel: ((tmp_path / "a.md"), tmp_path)
                        if rel == "a.md" else (None, None))
    (tmp_path / "a.md").write_text("# 标题\n\n正文", encoding="utf-8")

    args = type("A", (), {"kb": tmp_path / "kb.sqlite", "docs": None, "corpus": tmp_path})()
    stats: dict = {}
    docs = list(D.iter_docs(args, stats))
    assert [rel for _dh, rel, _t, _pk in docs] == ["a.md"]
    assert stats["unresolved"] == 1
