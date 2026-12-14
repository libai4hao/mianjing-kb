# -*- coding: utf-8 -*-
"""切题回归基线（docs/47 P0-3）：计量与容差判定。"""
from mianjing_kb import chunk_regress as cr


MD = """# 面经

## 1. 什么是 JVM 的类加载？
类加载分为加载、验证、准备、解析、初始化五步。

## 2. Redis 为什么快？
纯内存 + 单线程 + IO 多路复用。

## 知识点汇总
本节只是答案小节，不是题。
"""


def test_measure_reports_six_metrics():
    m = cr.measure(MD)
    assert set(m) == {"questions", "empty_answers", "weak_questions", "probe",
                      "answer_head_dropped", "a_bleed"}
    assert m["questions"] >= 2
    assert m["empty_answers"] >= 0
    assert m["weak_questions"] >= 0
    assert m["answer_head_dropped"] >= 0
    assert m["a_bleed"] >= 0


def test_measure_counts_answer_bleed(monkeypatch):
    """答案区里紧跟的独立问句行 = 疑似串题，门禁必须能量到（判据与 chunk_diag 同源）。"""
    items = [{"q": "什么是 AQS？", "a": "AQS 是队列同步器。\n什么是 CAS？\n"},
             {"q": "说说 GC？", "a": "垃圾回收。\n"}]
    monkeypatch.setattr(cr.chunker, "chunk_v2",
                        lambda text: {"items": items, "probe": [],
                                      "answer_head_dropped": 0})
    m = cr.measure("x")
    assert m["questions"] == 2
    assert m["a_bleed"] == 1


def test_features_describe_doc_shape():
    md = ("## 1. 什么是 JVM？\n"
          "```java\n"
          "int a = 1;\n"
          "```\n"
          "| 列 | 值 |\n"
          "|---|---|\n"
          "## 2. 说说 GC？\n"
          "垃圾回收。\n")
    f = cr.features(md)
    assert set(f) == {"code_fences", "table_rows", "max_answer_chars",
                      "long_answer_items", "no_qnum_ratio"}
    assert f["code_fences"] == 2
    assert f["table_rows"] == 2
    assert f["max_answer_chars"] > 0
    # 两题原文首行都带题号 → 无题号占比为 0
    assert f["no_qnum_ratio"] == 0.0


def test_features_no_qnum_uses_original_line(monkeypatch):
    """无题号占比必须按原文 span 首行判：chunk_v2 出口的 q 已剥掉题号前缀。"""
    md = "1. 什么是 JVM？\n分五步。\n\n说说 GC？\n垃圾回收。\n"
    items = [{"q": "什么是 JVM？", "a": "分五步。", "span": [0, 18]},
             {"q": "说说 GC？", "a": "垃圾回收。", "span": [19, 33]}]
    monkeypatch.setattr(cr.chunker, "chunk_v2",
                        lambda text: {"items": items, "probe": [],
                                      "answer_head_dropped": 0})
    f = cr.features(md)
    assert f["no_qnum_ratio"] == 0.5


def test_load_meta_tolerates_missing_and_broken(tmp_path):
    assert cr.load_meta(tmp_path / "nope.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert cr.load_meta(bad) == {}
    good = tmp_path / "good.json"
    good.write_text('{"docs": {"h1": {"layer": "正常"}}}', encoding="utf-8")
    assert cr.load_meta(good) == {"h1": {"layer": "正常"}}


def test_compare_fails_when_probe_grows():
    """probe（未归属区块）只许减不许增：涨了说明边界更没处理干净。"""
    base = _base(probe=2, prod_probe=1)
    cur = _base(probe=3, prod_probe=1)
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("probe" in f for f in v["fails"])


def test_compare_fails_when_bleed_grows():
    """答案串题（a_bleed）只许减不许增：涨了说明下一题题干被吞进上一题答案。"""
    base = _base(a_bleed=4, prod_a_bleed=2)
    cur = _base(a_bleed=5, prod_a_bleed=2)
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("a_bleed" in f for f in v["fails"])


def test_compare_passes_when_probe_and_bleed_shrink():
    base = _base(probe=2, prod_probe=1, a_bleed=4, prod_a_bleed=2)
    cur = _base(probe=1, prod_probe=0, a_bleed=3, prod_a_bleed=1)
    assert cr.compare(cur, base)["verdict"] == "PASS"


def test_compare_passes_on_identical():
    base = {"total": {"questions": 100, "empty_answers": 10, "weak_questions": 3},
            "per_doc": {"h1": {"questions": 100}}}
    cur = {"total": {"questions": 101, "empty_answers": 10, "weak_questions": 3},
           "per_doc": {"h1": {"questions": 101}}}
    assert cr.compare(cur, base)["verdict"] == "PASS"


def test_compare_fails_on_question_jump():
    base = {"total": {"questions": 100, "empty_answers": 10, "weak_questions": 3},
            "per_doc": {"h1": {"questions": 100}}}
    cur = {"total": {"questions": 140, "empty_answers": 10, "weak_questions": 3},
           "per_doc": {"h1": {"questions": 140}}}
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("questions" in f for f in v["fails"])


def test_compare_fails_when_weak_questions_grow():
    base = {"total": {"questions": 100, "empty_answers": 10, "weak_questions": 3},
            "per_doc": {"h1": {"questions": 100}}}
    cur = {"total": {"questions": 100, "empty_answers": 10, "weak_questions": 4},
           "per_doc": {"h1": {"questions": 100}}}
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("weak_questions" in f for f in v["fails"])


def test_compare_fails_on_missing_mirror():
    base = {"total": {"questions": 10, "empty_answers": 0, "weak_questions": 0},
            "per_doc": {"h1": {"questions": 10}}}
    cur = {"total": {"questions": 0, "empty_answers": 0, "weak_questions": 0},
           "per_doc": {"h1": {"missing": True}}}
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("镜像缺失" in f for f in v["fails"])


def test_incomplete_baseline_cannot_pass():
    """#5：基线侧 missing 不再被跳过；清单文档在基线缺失同样 FAIL。"""
    base = {"missing": 2, "total": {"questions": 0, "empty_answers": 0, "weak_questions": 0},
            "per_doc": {"h1": {"missing": True}, "h2": {"missing": True}}}
    cur = {"missing": 2, "total": {"questions": 0, "empty_answers": 0, "weak_questions": 0},
           "per_doc": {"h1": {"missing": True}, "h2": {"missing": True}}}
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("基线不完整" in f for f in v["fails"])
    # 当前清单有 h3 而基线没有 → 基线与清单不一致
    cur2 = {"missing": 0, "total": {"questions": 5, "empty_answers": 0, "weak_questions": 0},
            "per_doc": {"h3": {"questions": 5}}}
    base2 = {"missing": 0, "total": {"questions": 5, "empty_answers": 0, "weak_questions": 0},
             "per_doc": {"h1": {"questions": 5}}}
    v2 = cr.compare(cur2, base2)
    assert v2["verdict"] == "FAIL" and any("基线缺少该文档" in f for f in v2["fails"])


def test_content_hash_change_fails_even_within_tolerance():
    """#6：计数在容差内但 md 内容已变 → FAIL（须显式重建基线）。"""
    base = {"missing": 0, "total": {"questions": 10, "empty_answers": 0, "weak_questions": 0},
            "per_doc": {"h1": {"questions": 10, "md_hash": "a" * 64}}}
    cur = {"missing": 0, "total": {"questions": 10, "empty_answers": 0, "weak_questions": 0},
           "per_doc": {"h1": {"questions": 10, "md_hash": "b" * 64}}}
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("内容已变化" in f for f in v["fails"])
    # 旧基线无 md_hash：保持旧行为（只比计数）
    base_old = {"missing": 0, "total": {"questions": 10, "empty_answers": 0, "weak_questions": 0},
                "per_doc": {"h1": {"questions": 10}}}
    assert cr.compare(cur, base_old)["verdict"] == "PASS"


def test_make_refuses_incomplete_baseline(tmp_path, monkeypatch, capsys):
    """#5：--make 有 missing 篇时拒绝写基线并非 0 退出。"""
    docs = tmp_path / "docs.txt"
    docs.write_text("h1\nh2\n", encoding="utf-8")
    baseline = tmp_path / "base.json"
    monkeypatch.setattr(cr, "run", lambda *a, **k: {
        "docs": 2, "missing": 2,
        "total": {"questions": 0, "empty_answers": 0, "weak_questions": 0, "probe": 0},
        "per_doc": {"h1": {"missing": True}, "h2": {"missing": True}}})
    rc = cr.main(["--docs", str(docs), "--baseline", str(baseline), "--make"])
    assert rc == 2 and not baseline.exists()
    assert "不完整基线" in capsys.readouterr().err


# ---- 生产链路口径（text_of → chunk_v2）与 structure_loss ----

def _base(**over):
    total = {"questions": 100, "empty_answers": 10, "weak_questions": 3, "probe": 0,
             "prod_questions": 100, "prod_empty_answers": 10,
             "prod_weak_questions": 3, "prod_probe": 0}
    total.update(over)
    return {"missing": 0, "total": total,
            "per_doc": {"h1": {"questions": 100, "prod_questions": 100,
                               "empty_answers": 10, "weak_questions": 3,
                               "prod_empty_answers": 10, "prod_weak_questions": 3}}}


def test_measure_chain_reports_both_pipelines():
    """门禁必须同时量原始 md 与生产链路（text_of 产物），否则量错管线。"""
    m = cr.measure_chain(MD, MD)
    assert set(m) == (set(cr.KEYS) | {cr.PROD_PREFIX + k for k in cr.KEYS}
                      | {"structure_loss", "prod_empty"})
    assert m["questions"] == m["prod_questions"] >= 2
    assert m["structure_loss"] is False
    assert m["prod_empty"] is False


def test_measure_chain_flags_structure_loss():
    """原始 md 能切出题、生产链路读到内容却 0 题 → structure_loss（docs/16 G2-b）。"""
    m = cr.measure_chain(MD, "相关知识补充\n\n本文讲 Java 集合与线程。\n")
    assert m["questions"] >= 2
    assert m["prod_questions"] == 0
    assert m["prod_empty"] is False
    assert m["structure_loss"] is True


def test_measure_chain_short_doc_is_not_structure_loss():
    """低于 MIN_CHARS 的件 text_of 返回 ""，生产同样判 no_questions——不是丢结构。"""
    m = cr.measure_chain(MD, "")
    assert m["questions"] >= 2
    assert m["prod_empty"] is True
    assert m["structure_loss"] is False


def test_compare_fails_on_structure_loss():
    """structure_loss 不看基线、无条件 FAIL：静默 0 题不许进基线。"""
    base = _base()
    cur = _base(prod_questions=0)
    cur["per_doc"] = {"h1": {**base["per_doc"]["h1"], "prod_questions": 0,
                             "structure_loss": True}}
    v = cr.compare(cur, base)
    assert v["verdict"] == "FAIL" and any("structure_loss" in f for f in v["fails"])


def test_compare_fails_on_prod_question_jump():
    v = cr.compare(_base(prod_questions=140), _base())
    assert v["verdict"] == "FAIL" and any("prod_questions" in f for f in v["fails"])


def test_compare_fails_when_prod_weak_questions_grow():
    v = cr.compare(_base(prod_weak_questions=4), _base())
    assert v["verdict"] == "FAIL" and any("prod_weak_questions" in f for f in v["fails"])


def test_make_refuses_structure_loss_baseline(tmp_path, monkeypatch, capsys):
    """--make 遇 structure_loss 拒绝写基线：丢题不得被基线化。"""
    docs = tmp_path / "docs.txt"
    docs.write_text("h1\n", encoding="utf-8")
    baseline = tmp_path / "base.json"
    monkeypatch.setattr(cr, "run", lambda *a, **k: {
        "docs": 1, "missing": 0, "structure_loss": 1,
        "total": {"questions": 2, "empty_answers": 0, "weak_questions": 0, "probe": 0,
                  "prod_questions": 0, "prod_empty_answers": 0,
                  "prod_weak_questions": 0, "prod_probe": 0},
        "per_doc": {"h1": {"questions": 2, "prod_questions": 0, "structure_loss": True}}})
    rc = cr.main(["--docs", str(docs), "--baseline", str(baseline), "--make"])
    assert rc == 2 and not baseline.exists()
    assert "structure_loss" in capsys.readouterr().err


# ---------------- 2026-12-10 评审：--make 必须 --force（S1） ----------------

def _clean_result():
    return {"docs": 1, "missing": 0, "structure_loss": 0,
            "total": {"questions": 2, "empty_answers": 0, "weak_questions": 0, "probe": 0,
                      "answer_head_dropped": 0, "a_bleed": 0,
                      "prod_questions": 2, "prod_empty_answers": 0,
                      "prod_weak_questions": 0, "prod_probe": 0,
                      "prod_answer_head_dropped": 0, "prod_a_bleed": 0},
            "per_doc": {"h1": {"questions": 2, "md_hash": "abc"}}}


def test_make_requires_force(tmp_path, monkeypatch, capsys):
    """基线是回归门禁唯一事实：不给 --force 不许覆盖（防"改完顺手 --make"变绿）。"""
    docs = tmp_path / "docs.txt"
    docs.write_text("h1\n", encoding="utf-8")
    baseline = tmp_path / "base.json"
    monkeypatch.setattr(cr, "run", lambda *a, **k: _clean_result())
    rc = cr.main(["--docs", str(docs), "--baseline", str(baseline), "--make"])
    assert rc == 2 and not baseline.exists()
    assert "--force" in capsys.readouterr().err
    rc = cr.main(["--docs", str(docs), "--baseline", str(baseline), "--make", "--force"])
    assert rc == 0 and baseline.exists()


def test_resolve_text_uses_shared_decoder(tmp_path):
    """2026-12-10 评审 M3：原始 md 口径必须走 kb/textio 的解码顺序。

    gb18030 件在旧实现（utf-8 + errors="ignore"）下会被静默丢字节，双口径对比
    把"解码差异"误判成"切题差异"。
    """
    import sqlite3
    corpus = tmp_path / "corpus"
    md = corpus / "20-题库MD" / "题库" / "综合"
    md.mkdir(parents=True)
    p = md / "甲.md"
    p.write_bytes("什么是 JVM？".encode("gb18030"))
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE document_products(doc_hash TEXT, md_rel TEXT)")
    con.execute("INSERT INTO document_products VALUES('h1', '题库/综合/甲.md')")
    con.commit()
    got = cr.resolve_text(con, corpus, "h1")
    assert got is not None
    text, digest, path = got
    assert text == "什么是 JVM？" and path == p and digest


def test_repo_baseline_matches_docs_list():
    """清单与基线必须对齐且每篇带 md_hash；基线被改动要能被 pytest 抓到。"""
    import json
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    docs = [x.strip() for x in
            (repo / "eval/chunk_regress/docs.txt").read_text(encoding="utf-8").splitlines()
            if x.strip() and not x.startswith("#")]
    base = json.loads((repo / "eval/chunk_regress/baseline.json").read_text(encoding="utf-8"))
    assert base["docs"] == len(docs)
    assert set(base["per_doc"]) == set(docs)
    for h, v in base["per_doc"].items():
        assert v.get("md_hash"), f"{h} 缺 md_hash（内容绑定失效）"
        for k in cr.MONOTONIC_KEYS:
            assert k in v, f"{h} 缺计量项 {k}"


# ---------- 评审 T65 回归 ----------

def test_resolve_text_reads_file_once(tmp_path, monkeypatch):
    """T65：指纹与正文必须来自同一份字节——不得为取正文再读一次文件。

    修复前 `resolve_text` 先 `read_bytes()` 算指纹、再让 textio 读一次取正文；两次读之间
    文件被改写时，"指纹一致"与"计量一致"会指向不同版本，基线绑定失去意义。
    """
    import sqlite3
    from pathlib import Path

    corpus = tmp_path / "corpus"
    (corpus / "20-题库MD").mkdir(parents=True)
    md = corpus / "20-题库MD" / "a.md"
    body = "# 标题\n\n1. 什么是 JVM？\n\n虚拟机。\n"
    md.write_bytes(body.encode("utf-8"))          # 写字节：避免 write_text 在 Windows 上转 CRLF

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE document_products(doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO document_products VALUES('h1', 'a.md')")
    conn.commit()

    calls: list[str] = []
    real_read = Path.read_bytes

    def counting(self):
        calls.append(str(self))
        return real_read(self)

    def forbid(_p):
        raise AssertionError("resolve_text 不得为取正文再读一次文件（指纹与文本必须同源）")

    monkeypatch.setattr(Path, "read_bytes", counting)
    monkeypatch.setattr(cr.textio, "read_text_info", forbid)

    text, digest, path = cr.resolve_text(conn, corpus, "h1")
    conn.close()
    # #64 之后这一次读走 `textio.read_bytes(root=)`（句柄级 no-follow），不再经过
    # `Path.read_bytes`；契约不变：**只读一次**，指纹与正文同源。修复前这里会是 2 次。
    assert calls == []
    assert digest == cr._digest(body.encode("utf-8"))
    assert "JVM" in text and path == md
