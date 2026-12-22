# -*- coding: utf-8 -*-
"""gate 的端到端行为：健康 md 通过，坏字体 md 判 fail(乱码)，短文判 fail(过短)。

P0-2 适配（2026-11-17 审核）：gate.py 改三态（pass/review/fail）+ rows 结构后，
原四态断言（garbled/non_content）相应改为 fail 的两种 reason。
"""
import json

from mianjing_kb.gate import main


def write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_gate_verdicts(tmp_path, capsys):
    md = tmp_path / "md"
    healthy = ("# JVM 内存模型\n\n堆、方法区、虚拟机栈、本地方法栈、程序计数器。"
               "垃圾回收器：Serial、Parallel、CMS、G1、ZGC。G1 把堆划分为 Region，"
               "按停顿时间目标挑选回收收益最高的 Region，称为优先列表。") * 12
    write(md / "healthy.md", healthy)
    write(md / "garbled.md", "5.2̵ ړ\u0af2ୗ᭗ᦔᶎᦶෆቘ " * 20)
    write(md / "short.md", "太短了")

    assert main(["--md-dir", str(md), "--no-db"]) == 0
    out = json.loads(capsys.readouterr().out.split("\n\n--- ")[0])

    assert out["files"] == 3
    assert out["passed"] == 1
    assert out["failed"] == 2          # garbled → fail(乱码)；short → fail(过短)
    assert out["review"] == 0


def test_gate_report_rows(tmp_path, capsys):
    md = tmp_path / "md"
    write(md / "a.md", "中文内容占绝大多数，这里只是测试报告落盘。" * 20)
    out_file = tmp_path / "report.json"
    main(["--md-dir", str(md), "--no-db", "--out", str(out_file)])
    capsys.readouterr()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    # P0-2：报告结构 = {summary, thresholds, rows, collisions}，与 dispatch/ocr_merge 消费口径一致
    assert data["summary"]["files"] == 1
    assert data["rows"][0]["md"].endswith("a.md")
    assert data["rows"][0]["state"] == "pass"
    assert data["thresholds"]["nfkc"] is True


def test_sentinel_data_shape():
    """哨兵回归集数据形状（离线校验；判定行为本身由 --sentinel 对生产语料跑）。"""
    from mianjing_kb.gate import CASES, PAIRS
    assert len(CASES) == 13 and len(PAIRS) == 2
    assert len({rel for rel, _ in CASES}) == 13                      # 无重复
    assert all(w in ("pass", "review", "fail") for _, w in CASES)
    assert all(w in ("同件", "不同件") for w, _a, _b in PAIRS)


def test_metrics_ignores_whitespace_page_markers():
    from mianjing_kb.gate import metrics
    raw = "===== page 1 =====\n" + "中文内容" * 30 + "\n" * 200
    m = metrics(raw)
    assert m["chars"] == 120          # 空白 / 分页标记不计入长度
    assert m["fixed"] >= 0            # 不再用 -1 冒充计数


def test_bad_chars_allow_greek_emoji_but_reject_box_drawing():
    from mianjing_kb.gate import metrics
    assert metrics("λ Θ Ω μ " * 20)["bad"] == 0.0
    assert metrics("😀" * 10)["bad"] == 0.0
    assert metrics("■ □ " * 10)["bad"] == 1.0


def test_md_path_keeps_dotted_stem(tmp_path, monkeypatch):
    from mianjing_kb import gate
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", tmp_path)
    e = {"category": "题库", "topic": "Java", "title": "v3.0-JavaGuide面试突击版.pdf",
         "rel": "x.pdf"}
    assert gate.md_path_for(e).name == "v3.0-JavaGuide面试突击版.md"


def test_resolve_md_uses_hash_variant(tmp_path, monkeypatch):
    from mianjing_kb import gate
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", tmp_path)
    target = tmp_path / "题库" / "Java" / "foo__deadbeef.md"
    write(target, "中文" * 100)
    e = {"category": "题库", "topic": "Java", "title": "foo.pdf", "rel": "x.pdf",
         "doc_hash": "deadbeef00"}
    assert gate.resolve_md(e, {}) == target


def test_resolve_md_does_not_bind_unrelated_same_name(tmp_path, monkeypatch):
    from mianjing_kb import gate
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", tmp_path / "md")
    other = tmp_path / "other" / "README.md"
    write(other, "无关内容")
    e = {"category": "题库", "topic": "Java", "title": "README.pdf", "rel": "x.pdf",
         "doc_hash": "deadbeef00"}
    idx = {"readme.md": [str(other)]}
    assert gate.resolve_md(e, idx) is None


def test_collisions_ignore_missing_and_duplicate_log_rows():
    from mianjing_kb.gate import collisions_of
    missing = [dict(rel="a.pdf", md="x.md", exists=False, doc_hash="a"),
               dict(rel="b.pdf", md="x.md", exists=False, doc_hash="b")]
    assert collisions_of(missing) == []
    dup = [dict(rel="a.pdf", md="x.md", exists=True, doc_hash="a"),
           dict(rel="a.pdf", md="x.md", exists=True, doc_hash="a")]
    assert collisions_of(dup) == []
    same = [dict(rel="a.pdf", md="x.md", exists=True, doc_hash="a"),
            dict(rel="b.pdf", md="x.md", exists=True, doc_hash="a")]
    assert collisions_of(same)[0]["kind"] == "同内容重复"
    real = [dict(rel="a.pdf", md="x.md", exists=True, doc_hash="a"),
            dict(rel="b.pdf", md="x.md", exists=True, doc_hash="b")]
    assert collisions_of(real)[0]["kind"] == "真覆盖(丢内容)"


def test_sentinel_all_miss_is_failure(tmp_path, monkeypatch, capsys):
    from mianjing_kb import gate
    monkeypatch.setattr(gate.config, "BUILD_DIR", tmp_path)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", tmp_path / "md")
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", tmp_path / "corpus")
    (tmp_path / "registry.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(gate, "CASES", [(r"missing\a.pdf", "pass")])
    monkeypatch.setattr(gate, "PAIRS", [])
    assert gate.run_sentinel() is False
    assert "防护触发" in capsys.readouterr().out


def test_audit_skips_unregistered_rows(tmp_path, monkeypatch):
    from mianjing_kb import gate
    build = tmp_path / "build"
    corpus = tmp_path / "corpus"
    md_root = tmp_path / "md"
    build.mkdir(); corpus.mkdir(); md_root.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    e = {"rel": "src\\foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java"}
    (build / "registry.json").write_text(json.dumps([e], ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(json.dumps([
        {"rel": "src\\foo.pdf", "ok": True},
        {"rel": "src\\missing.pdf", "ok": True},
    ], ensure_ascii=False), encoding="utf-8")
    write(md_root / "题库" / "Java" / "foo.md", "中文内容" * 60)
    report = gate.run_audit()
    assert report["summary"]["converted"] == 2
    assert report["summary"]["examined"] == 1
    assert report["summary"]["skipped_no_registry"] == 1


def test_audit_hash_variant_is_not_drift(tmp_path, monkeypatch):
    """F5：同目录、同 stem、hash8 对得上 doc_hash 的 md 是正常产物，不算 drift。"""
    from mianjing_kb import gate
    build, corpus, md_root = tmp_path / "build", tmp_path / "corpus", tmp_path / "md"
    for d in (build, corpus, md_root):
        d.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    e = {"rel": "src\\foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java",
         "doc_hash": "deadbeef00"}
    (build / "registry.json").write_text(json.dumps([e], ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(
        json.dumps([{"rel": "src\\foo.pdf", "ok": True}], ensure_ascii=False), encoding="utf-8")
    write(md_root / "题库" / "Java" / "foo__deadbeef.md", "中文内容" * 60)
    report = gate.run_audit()
    row = report["rows"][0]
    assert row["md"].endswith("foo__deadbeef.md")
    assert row["drift"] is False
    assert report["summary"]["drift"] == 0


def test_audit_different_document_same_name_is_still_drift(tmp_path, monkeypatch):
    """同名但落在别的目录、且确实指向同一 doc_hash → 仍记 drift（不能一并放宽）。"""
    from mianjing_kb import gate
    build, corpus, md_root = tmp_path / "build", tmp_path / "corpus", tmp_path / "md"
    for d in (build, corpus, md_root):
        d.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    e = {"rel": "src\\foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java",
         "doc_hash": "deadbeef00"}
    (build / "registry.json").write_text(json.dumps([e], ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(
        json.dumps([{"rel": "src\\foo.pdf", "ok": True}], ensure_ascii=False), encoding="utf-8")
    # 约定位置是 题库/Java/foo.md，实际同名文件漂到 面经/Java/（内容里带 doc_hash 才会被绑定）
    write(md_root / "面经" / "Java" / "foo.md", "deadbeef00\n" + "中文内容" * 60)
    report = gate.run_audit()
    assert report["rows"][0]["drift"] is True
    assert report["summary"]["drift"] == 1


def test_gate_and_textmetrics_definitions_do_not_drift():
    from mianjing_kb.gate import cross_check
    raw = "# 标题\n\n" + "中文内容，包含标点。ABC 123 " * 30
    c = cross_check(raw)
    assert c["cjk_delta"] < 0.02
    assert c["visible_delta"] < 40


def test_extract_gate_filter_blocks_review_and_fail():
    from mianjing_kb.extract import _filter_by_gate
    statuses = ({"a": "garbled"}, {"b": "low_cjk", "c": "pass"}, {})
    kept, skipped = _filter_by_gate([("a", "a"), ("b", "b"), ("c", "c"), ("d", "d")],
                                    statuses, require_gate=False)
    assert [x[0] for x in kept] == ["c", "d"]
    assert skipped == {"garbled": 1, "low_cjk": 1}
    kept, skipped = _filter_by_gate([("a", "a"), ("d", "d")], statuses, require_gate=True)
    assert kept == []
    assert skipped == {"garbled": 1, "ungated": 1}


def test_require_gate_rejects_stale_pass_after_md_change(tmp_path):
    """#27：pass 只对判定时那份 md 字节有效；内容变了而门禁没重跑 → stale_pass。"""
    from mianjing_kb.extract import _filter_by_gate
    from mianjing_kb.kb import hashing

    md = tmp_path / "a.md"
    md.write_text("判定时的内容", encoding="utf-8")
    bound = hashing.sha256_file(md)
    statuses = ({"a": "pass"}, {}, {"a": bound})
    kept, skipped = _filter_by_gate([("a", md)], statuses, require_gate=True)
    assert [x[0] for x in kept] == ["a"] and skipped == {}
    md.write_text("被 OCR/手改后的新内容", encoding="utf-8")
    kept, skipped = _filter_by_gate([("a", md)], statuses, require_gate=True)
    assert kept == [] and skipped == {"stale_pass": 1}
    # 历史行无 md_hash：--require-gate 下同样按陈旧处理；默认模式保持旧行为
    legacy = ({"a": "pass"}, {}, {})
    kept, skipped = _filter_by_gate([("a", md)], legacy, require_gate=True)
    assert kept == [] and skipped == {"stale_pass": 1}
    kept, skipped = _filter_by_gate([("a", md)], legacy, require_gate=False)
    assert [x[0] for x in kept] == ["a"]


def test_audit_records_md_hash(tmp_path, monkeypatch):
    """#27：--audit 行必须带 md_hash（sha256），供 extract 新鲜度校验。"""
    import hashlib

    from mianjing_kb import gate
    build, corpus, md_root = tmp_path / "build", tmp_path / "corpus", tmp_path / "md"
    for d in (build, corpus, md_root):
        d.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    monkeypatch.setattr(gate.config, "DB_PATH", tmp_path / "missing.sqlite")
    e = {"rel": "src/foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java"}
    (build / "registry.json").write_text(json.dumps([e], ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(
        json.dumps([{"rel": "src/foo.pdf", "ok": True}], ensure_ascii=False), encoding="utf-8")
    p = md_root / "题库" / "Java" / "foo.md"
    write(p, "中文内容" * 60)
    report = gate.run_audit()
    row = report["rows"][0]
    assert row["md_hash"] == hashlib.sha256(p.read_bytes()).hexdigest()
    assert row["state"] == "pass"


def test_audit_registry_hash_must_match_source_ledger(tmp_path, monkeypatch):
    """#28：registry doc_hash 指向别的源记录时弃用，改按源件字节重算，判定不得挂错源。"""
    from mianjing_kb import gate
    from mianjing_kb.kb import db as kbdb, hashing
    build, corpus, md_root = tmp_path / "build", tmp_path / "corpus", tmp_path / "md"
    for d in (build, corpus, md_root):
        d.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    kb_path = tmp_path / "kb.sqlite"
    monkeypatch.setattr(gate.config, "DB_PATH", kb_path)
    conn = kbdb.connect(kb_path)
    src_dir = corpus / "src"
    src_dir.mkdir()
    (src_dir / "foo.pdf").write_bytes(b"real-foo-bytes")
    real_hash = hashing.doc_hash(src_dir / "foo.pdf")
    for h, name, dirp in ((real_hash, "foo.pdf", "src"), ("bbbbbbbbbbbbbbbb", "bar.pdf", "src")):
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes,"
            " src_path, dir_path, status, batch_id, first_seen_at, last_seen_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (h, h + "0" * 48, name, ".pdf", 1, f"{dirp}/{name}", dirp, "classified",
             "t", "now", "now"))
    conn.commit()
    conn.close()
    # registry 把 bar 的 hash 冒挂到 foo 的 rel 上
    e = {"rel": "src/foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java",
         "doc_hash": "bbbbbbbbbbbbbbbb"}
    (build / "registry.json").write_text(json.dumps([e], ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(
        json.dumps([{"rel": "src/foo.pdf", "ok": True}], ensure_ascii=False), encoding="utf-8")
    write(md_root / "题库" / "Java" / "foo.md", "中文内容" * 60)
    report = gate.run_audit()
    assert report["summary"]["identity_mismatch"] == 1
    assert report["rows"][0]["doc_hash"] == real_hash


def test_audit_real_collision_is_fail_closed(tmp_path, monkeypatch):
    """#26：真覆盖冲突的源即使正文指标合格也降 fail，不得发布可抽题的 pass。"""
    from mianjing_kb import gate
    build, corpus, md_root = tmp_path / "build", tmp_path / "corpus", tmp_path / "md"
    for d in (build, corpus, md_root):
        d.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    monkeypatch.setattr(gate.config, "DB_PATH", tmp_path / "missing.sqlite")
    entries = [{"rel": f"src/{n}.pdf", "title": "同题.pdf", "category": "题库",
                "topic": "Java", "doc_hash": h}
               for n, h in (("a", "aaaaaaaaaaaaaaaa"), ("b", "bbbbbbbbbbbbbbbb"))]
    (build / "registry.json").write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(json.dumps(
        [{"rel": e["rel"], "ok": True} for e in entries], ensure_ascii=False), encoding="utf-8")
    write(md_root / "题库" / "Java" / "同题.md", "中文内容" * 60)   # 两源共用一份健康 md
    report = gate.run_audit()
    assert report["summary"]["real_collisions"] == 1
    assert report["summary"]["passed"] == 0
    assert all(r["state"] == "fail" and r.get("collision") for r in report["rows"])
    assert all("真覆盖" in r["reason"] for r in report["rows"])


def test_doc_hash_for_refuses_escape_from_corpus(tmp_path, monkeypatch):
    """convert_log 的 rel 可被手改：绝对路径 / `..` 不得让 gate 读语料外文件。"""
    import mianjing_kb.gate as gate
    from mianjing_kb.kb import config

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)

    assert gate._doc_hash_for("../outside.pdf", {}) is None
    assert gate._doc_hash_for(str(outside), {}) is None
    inside = corpus / "02-Java" / "a.pdf"
    inside.parent.mkdir()
    inside.write_bytes(b"%PDF-1.4 fake")
    assert gate._doc_hash_for("02-Java/a.pdf", {}) is not None
    assert gate._doc_hash_for("02-Java/a.pdf", {"doc_hash": "abc"}) == "abc"


# ---------- 第六轮审查回归（候选 R6-14） ----------

def test_md_dir_ledger_cleanup_escapes_like_wildcards(tmp_path):
    """R6-14：目录名里的 `_` 不是通配符——清理 a_b 的旧台账不能顺手删掉 aXb 的行。"""
    from mianjing_kb import gate
    from mianjing_kb.kb import db as kbdb
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    md_dir = tmp_path / "a_b"
    md_dir.mkdir()
    victim = str(tmp_path / "aXb" / "c.md")
    conn.execute("INSERT INTO gate_results (md_path, doc_hash, verdict, checked_at) "
                 "VALUES (?, NULL, 'pass', 'now')", (victim,))
    conn.commit()
    gate._write_md_dir_ledger(conn, md_dir)
    left = conn.execute("SELECT COUNT(*) FROM gate_results WHERE md_path=?",
                        (victim,)).fetchone()[0]
    conn.close()
    assert left == 1


def test_md_dir_ledger_still_cleans_same_dir(tmp_path):
    """转义修复不能把正主也放过：a_b 目录下消失的旧行必须删。"""
    from mianjing_kb import gate
    from mianjing_kb.kb import db as kbdb
    conn = kbdb.connect(tmp_path / "kb2.sqlite")
    md_dir = tmp_path / "a_b"
    md_dir.mkdir()
    stale = str(md_dir / "gone.md")
    conn.execute("INSERT INTO gate_results (md_path, doc_hash, verdict, checked_at) "
                 "VALUES (?, NULL, 'pass', 'now')", (stale,))
    conn.commit()
    gate._write_md_dir_ledger(conn, md_dir)
    left = conn.execute("SELECT COUNT(*) FROM gate_results WHERE md_path=?",
                        (stale,)).fetchone()[0]
    conn.close()
    assert left == 0


def test_md_dir_main_writes_ledger_unless_no_db(tmp_path, capsys):
    """2026-12-22 评审 P0-5：`--md-dir` 必须真的写四态台账。

    旧条件是 `not args.no_db and args.audit`，而 --md-dir 与 --audit 互斥，
    `_write_md_dir_ledger` 在 main 里永远进不去（docstring 与 docs/33 都说会写）。
    """
    from mianjing_kb.kb import db as kbdb
    md = tmp_path / "md"
    write(md / "a.md", "中文内容占绝大多数，这里只是测试台账写入。" * 20)
    db_path = tmp_path / "kb.sqlite"
    kbdb.connect(db_path).close()

    assert main(["--md-dir", str(md), "--db", str(db_path),
                 "--out", str(tmp_path / "r.json")]) == 0
    capsys.readouterr()
    conn = kbdb.connect(db_path, create=False, readonly=True)
    rows = conn.execute("SELECT md_path, doc_hash, verdict FROM gate_results").fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0]["md_path"].endswith("a.md")
    assert rows[0]["doc_hash"] is None          # --md-dir 行归自己所有（T51）
    assert rows[0]["verdict"]


def test_md_dir_no_db_skips_ledger(tmp_path, capsys):
    """--no-db 仍然不写台账（只出报告）。"""
    from mianjing_kb.kb import db as kbdb
    md = tmp_path / "md"
    write(md / "a.md", "中文内容占绝大多数，这里只是测试台账写入。" * 20)
    db_path = tmp_path / "kb2.sqlite"
    kbdb.connect(db_path).close()

    assert main(["--md-dir", str(md), "--db", str(db_path), "--no-db",
                 "--out", str(tmp_path / "r2.json")]) == 0
    capsys.readouterr()
    conn = kbdb.connect(db_path, create=False, readonly=True)
    n = conn.execute("SELECT COUNT(*) FROM gate_results").fetchone()[0]
    conn.close()
    assert n == 0


def test_md_dir_without_ledger_db_only_reports(tmp_path, capsys):
    """台账库不存在时只出报告并告警——gate 不该顺手建一个空 kb.sqlite。"""
    md = tmp_path / "md"
    write(md / "a.md", "中文内容占绝大多数，这里只是测试台账写入。" * 20)
    missing = tmp_path / "nope.sqlite"

    assert main(["--md-dir", str(md), "--db", str(missing),
                 "--out", str(tmp_path / "r3.json")]) == 0
    err = capsys.readouterr().err
    assert "台账库不存在" in err
    assert not missing.exists()


# ---------- 评审 T51 / T52 回归 ----------

def test_md_dir_ledger_does_not_clobber_audit_row(tmp_path, capsys):
    """T51：--md-dir 不得覆盖同 md_path 的 --audit 行（doc_hash/md_hash 归 --audit 所有）。

    修复前用 INSERT OR REPLACE（md_path 是主键），audit 行被整行换成 doc_hash=NULL、
    md_hash 丢失，而 audit 清理循环只认 doc_hash IS NOT NULL → 无法自愈。
    """
    from mianjing_kb import gate
    from mianjing_kb.kb import db as kbdb
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    write(md_dir / "a.md", "中文内容" * 60)
    md_path = str(md_dir / "a.md")
    conn.execute(
        "INSERT INTO gate_results (md_path, doc_hash, md_hash, visible_chars, cjk_chars, "
        "cjk_ratio, garbled_ratio, valid_ratio, verdict, checked_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (md_path, "h1", "m" * 16, 10, 10, 1.0, 0.0, 1.0, "pass", "now"))
    conn.commit()

    gate._write_md_dir_ledger(conn, md_dir)
    row = conn.execute("SELECT doc_hash, md_hash, verdict FROM gate_results WHERE md_path=?",
                       (md_path,)).fetchone()
    conn.close()
    assert row["doc_hash"] == "h1"            # 修复前被写成 None
    assert row["md_hash"] == "m" * 16         # 修复前整行替换后丢失
    assert row["verdict"] == "pass"
    assert "跳过覆盖" in capsys.readouterr().err


def test_md_dir_ledger_still_updates_its_own_rows(tmp_path):
    """T51 护栏：doc_hash IS NULL 的行仍归 --md-dir，重复扫描必须正常更新而不是跳过。"""
    from mianjing_kb import gate
    from mianjing_kb.kb import db as kbdb
    conn = kbdb.connect(tmp_path / "kb.sqlite")
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    write(md_dir / "a.md", "中文内容" * 60)
    md_path = str(md_dir / "a.md")
    conn.execute("INSERT INTO gate_results (md_path, doc_hash, verdict, checked_at) "
                 "VALUES (?, NULL, 'fail', 'old')", (md_path,))
    conn.commit()

    gate._write_md_dir_ledger(conn, md_dir)
    row = conn.execute("SELECT doc_hash, verdict, checked_at FROM gate_results WHERE md_path=?",
                       (md_path,)).fetchone()
    conn.close()
    assert row["doc_hash"] is None
    assert row["verdict"] != "fail"           # 旧结论被本次扫描刷新
    assert row["checked_at"] != "old"


def _audit_env(tmp_path, monkeypatch, registry, convert_log):
    """--audit 用的最小环境：registry/convert_log + 空的语料根与题库根。"""
    from mianjing_kb import gate
    build, corpus, md_root = tmp_path / "build", tmp_path / "corpus", tmp_path / "md"
    for d in (build, corpus, md_root):
        d.mkdir()
    monkeypatch.setattr(gate.config, "BUILD_DIR", build)
    monkeypatch.setattr(gate.config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(gate.config, "QUESTION_MD_DIR", md_root)
    (build / "registry.json").write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
    (build / "convert_log.json").write_text(json.dumps(convert_log, ensure_ascii=False),
                                            encoding="utf-8")
    return gate, md_root


_HEALTHY = ("# JVM 内存模型\n\n堆、方法区、虚拟机栈、本地方法栈、程序计数器。"
            "垃圾回收器：Serial、Parallel、CMS、G1、ZGC。G1 把堆划分为 Region，"
            "按停顿时间目标挑选回收收益最高的 Region，称为优先列表。") * 12


def test_strict_fails_when_nothing_was_examined(tmp_path, monkeypatch):
    """T52：registry 全缺 → rows 为空 → --strict 必须返回 1（旧判据 fail-open 返回 0）。"""
    gate, _md_root = _audit_env(tmp_path, monkeypatch, [], [{"rel": "src\\foo.pdf", "ok": True}])
    assert gate.main(["--audit", "--strict", "--no-db", "--out", str(tmp_path / "r.json")]) == 1


def test_strict_fails_when_registry_rows_skipped(tmp_path, monkeypatch):
    """T52：convert_log 有件但 registry 缺行 → skipped_no_registry>0 → --strict 返回 1。"""
    gate, md_root = _audit_env(
        tmp_path, monkeypatch,
        [{"rel": "src\\foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java"}],
        [{"rel": "src\\foo.pdf", "ok": True}, {"rel": "src\\missing.pdf", "ok": True}])
    write(md_root / "题库" / "Java" / "foo.md", _HEALTHY)
    assert gate.main(["--audit", "--strict", "--no-db", "--out", str(tmp_path / "r.json")]) == 1


def test_strict_passes_when_everything_is_examined(tmp_path, monkeypatch):
    """T52 护栏：全部被检查、无缺行无对账纠正时 --strict 仍返回 0。"""
    gate, md_root = _audit_env(
        tmp_path, monkeypatch,
        [{"rel": "src\\foo.pdf", "title": "foo.pdf", "category": "题库", "topic": "Java"}],
        [{"rel": "src\\foo.pdf", "ok": True}])
    write(md_root / "题库" / "Java" / "foo.md", _HEALTHY)
    assert gate.main(["--audit", "--strict", "--no-db", "--out", str(tmp_path / "r.json")]) == 0


def test_gate_report_written_atomically(tmp_path, monkeypatch):
    """T87：gate_report.json 必须原子写（T73 同类未覆盖）。

    消费者 merge_ocr（按 gate_report 判"已有结论"）与 status 都会读它；半截 JSON 会让
    补录把 md 当"没有结论"重做，或让 status 抛 JSONDecodeError。
    """
    from mianjing_kb import gate

    calls = []
    real = gate.atomic.atomic_write_text

    def spy(path, text, encoding="utf-8"):
        calls.append(str(path))
        return real(path, text, encoding)

    monkeypatch.setattr(gate.atomic, "atomic_write_text", spy)
    md = tmp_path / "md"
    md.mkdir()
    write(md / "a.md", "# 标题\n\n" + "中文正文内容" * 120 + "\n")
    out = tmp_path / "gate_report.json"
    assert main(["--md-dir", str(md), "--out", str(out), "--no-db"]) == 0
    assert str(out) in calls                       # 修复前直接 write_text，calls 为空
    assert json.loads(out.read_text(encoding="utf-8"))["rows"]

def test_audit_prefers_document_products_md_rel_over_legacy_copy(tmp_path, monkeypatch):
    """台账登记的规范产物 md_rel 优先于同路径旧副本，且不记 drift。"""
    import sqlite3
    gate, md_root = _audit_env(
        tmp_path, monkeypatch,
        [{"rel": "src\\foo.pdf", "title": "foo.pdf", "category": "题库",
          "topic": "综合", "doc_hash": "abcd1234deadbeef"}],
        [{"rel": "src\\foo.pdf", "ok": True}])
    legacy = md_root / "题库" / "综合" / "foo.md"
    canonical = md_root / "题库" / "Java" / "foo__abcd1234.md"
    write(legacy, _HEALTHY)
    write(canonical, _HEALTHY)
    db_path = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("CREATE TABLE source_documents (doc_hash TEXT, dir_path TEXT, file_name TEXT)")
    conn.execute("INSERT INTO document_products VALUES (?, ?)",
                 ("abcd1234deadbeef", "题库/Java/foo__abcd1234.md"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(gate.config, "DB_PATH", db_path)
    out = tmp_path / "report.json"
    assert gate.main(["--audit", "--strict", "--no-db", "--out", str(out)]) == 0
    row = json.loads(out.read_text(encoding="utf-8"))["rows"][0]
    assert row["md"].replace("\\", "/").endswith("题库/Java/foo__abcd1234.md")
    assert row["state"] == "pass" and row["drift"] is False
