# -*- coding: utf-8 -*-
"""holdout 候选抽选：固定窗口、dev 排除、固定种子与工作纸输出。"""
import json
import sqlite3

from mianjing_kb import chunk_holdout


def test_load_dev_hashes_rejects_missing_and_bad_quotas(tmp_path):
    try:
        chunk_holdout.load_dev_hashes(tmp_path / "missing.json")
        raise AssertionError("expected FileNotFoundError")
    except FileNotFoundError:
        pass
    for raw in ("编号题库:0", "编号题库:-1", "编号题库:abc", "未知:2"):
        try:
            chunk_holdout._parse_quotas(raw)
            raise AssertionError(f"expected ValueError: {raw}")
        except ValueError:
            pass


def test_window_for_short_and_long():
    lines = [f"line {i}" for i in range(1, 301)]
    w1 = chunk_holdout._window_for(lines, "dh1", "sha-a", 120)
    w2 = chunk_holdout._window_for(lines, "dh1", "sha-a", 120)
    assert w1 == w2  # 同文档身份/内容哈希永远得到同一窗口
    ws, we, rule = w1
    assert rule == "hash_seeded" and 1 <= ws <= we <= 300 and we - ws + 1 == 120
    assert chunk_holdout._window_for(lines[:30], "dh1", "sha-a", 120) == (
        1, 30, "full_doc")
    # 空文本不得返回 [1,1] 占位窗口。
    assert chunk_holdout._window_for([], "dh1", "sha-a", 120) == (
        None, None, "empty_text")


def test_window_and_profile_do_not_depend_on_chunker_predictions(tmp_path, monkeypatch):
    from mianjing_kb import chunker

    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    lines = ["# 题库", ""]
    for i in range(1, 21):
        lines += [f"## {i}. 问题{i}？", f"这是第 {i} 题的答案正文，长度足够。", ""]
    (md_dir / "a.md").write_text("\n".join(lines), encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents "
                 "(doc_hash TEXT, category TEXT, collection TEXT, status TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('dh1', '题库', 'c', 'processed')")
    conn.execute("INSERT INTO document_products VALUES ('dh1', 'a.md')")
    conn.commit()
    row = {"doc_hash": "dh1", "category": "题库", "md_rel": "a.md"}
    try:
        monkeypatch.setattr(chunker, "chunk_v2", lambda _t: {"items": []})
        r0, _ = chunk_holdout.profile_candidates(conn, tmp_path, [row], window_lines=5)
        fake = [{"span": (i * 3, i * 3 + 1)} for i in range(1, 6)]
        monkeypatch.setattr(chunker, "chunk_v2", lambda _t: {"items": fake})
        r1, _ = chunk_holdout.profile_candidates(conn, tmp_path, [row], window_lines=5)
    finally:
        conn.close()
    a, b = r0[0], r1[0]
    assert a["window_start_line"] == b["window_start_line"]
    assert a["window_end_line"] == b["window_end_line"]
    assert a["window_rule"] == b["window_rule"] == "hash_seeded"
    assert a["doc_shape_guess"] == b["doc_shape_guess"]
    assert a["features"]["n_pred"] != b["features"]["n_pred"]  # 预测仅作诊断



def test_empty_text_has_null_window_and_no_worksheet_lines(tmp_path):
    rec = {"doc_hash": "e1", "doc_shape_guess": "教程叙述", "doc_shape_confidence": "low",
           "split": "holdout", "status": "ok", "candidate_status": "needs_confirmation",
           "text_sha256": "abc", "n_lines": 0, "empty_text": True,
           "window_start_line": None, "window_end_line": None,
           "window_rule": "empty_text"}
    sheet = chunk_holdout.make_worksheet([rec], {"e1": ""})
    d = sheet["docs"]["e1"]
    assert d["empty_text"] is True and d["lines"] == []
    assert d["window_start_line"] is None and d["window_end_line"] is None
    assert "空文本" in d["note"]
    man = chunk_holdout.make_manifest([rec], quotas={"教程叙述": 1}, seed=1,
                                      window_lines=120,
                                      dev_seed=tmp_path / "dev_seed.json")
    assert man["summary"]["docs_empty"] == 1
    assert man["docs"]["e1"]["window_start_line"] is None


def test_profile_candidates_marks_empty_text(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    (md_dir / "e.md").write_text("", encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents "
                 "(doc_hash TEXT, category TEXT, collection TEXT, status TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('e1', '教程', 'c', 'processed')")
    conn.execute("INSERT INTO document_products VALUES ('e1', 'e.md')")
    conn.commit()
    try:
        recs, texts = chunk_holdout.profile_candidates(
            conn, tmp_path, [{"doc_hash": "e1", "category": "教程", "md_rel": "e.md"}])
    finally:
        conn.close()
    assert len(recs) == 1
    rec = recs[0]
    assert rec["n_lines"] == 0 and rec["empty_text"] is True
    assert rec["window_start_line"] is None and rec["window_end_line"] is None
    assert rec["window_rule"] == "empty_text"
    assert texts["e1"] == ""


def test_select_holdout_stratified_and_deterministic():
    recs = []
    for i in range(6):
        recs.append({"doc_hash": f"a{i}", "doc_shape_guess": "编号题库"})
        recs.append({"doc_hash": f"b{i}", "doc_shape_guess": "笔试卷"})
    quotas = {"编号题库": 2, "笔试卷": 3}
    got1 = chunk_holdout.select_holdout(recs, quotas, seed=7)
    got2 = chunk_holdout.select_holdout(recs, quotas, seed=7)
    assert [r["doc_hash"] for r in got1] == [r["doc_hash"] for r in got2]
    assert sum(r["doc_shape_guess"] == "编号题库" for r in got1) == 2
    assert sum(r["doc_shape_guess"] == "笔试卷" for r in got1) == 3


def test_cli_holdout_excludes_dev_and_writes_worksheet(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    md = ("# 题库\n\n## 1. 什么是 JVM？\nJVM 是 Java 虚拟机，这段答案足够长以通过切题门槛检查。\n\n"
          "## 2. Redis 为什么快？\n纯内存操作、单线程模型配合 IO 多路复用，这段答案也足够长。\n")
    for name in ("a.md", "b.md", "c.md"):
        (md_dir / name).write_text(md, encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents "
                 "(doc_hash TEXT, category TEXT, collection TEXT, status TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    for dh, name in (("dev1", "a.md"), ("hold1", "b.md"), ("hold2", "c.md")):
        conn.execute("INSERT INTO source_documents VALUES (?, '真题', 'c', 'processed')", (dh,))
        conn.execute("INSERT INTO document_products VALUES (?, ?)", (dh, name))
    conn.execute("INSERT INTO source_documents VALUES ('rej', '真题', 'c', 'rejected')")
    conn.execute("INSERT INTO document_products VALUES ('rej', 'a.md')")
    conn.commit()
    conn.close()
    dev = tmp_path / "dev_seed.json"
    dev.write_text(json.dumps({"docs": {"dev1": {}}}), encoding="utf-8")
    out = tmp_path / "holdout_seed.json"
    ws = tmp_path / "worksheet.json"
    rc = chunk_holdout.main(["--db", str(db), "--corpus-root", str(tmp_path),
                             "--dev-seed", str(dev), "--out", str(out),
                             "--worksheet", str(ws), "--quotas", "笔试卷:1",
                             "--window-lines", "5", "--json"])
    assert rc == 0
    # 清单/工作纸固定 LF：冻结清单按工作区字节钉 sha256/size，CRLF 会让 CI 校验失败
    assert b"\r" not in out.read_bytes() and b"\r" not in ws.read_bytes()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["summary"]["docs_total"] == 1
    dh = next(iter(data["docs"]))
    assert dh in ("hold1", "hold2")
    d = data["docs"][dh]
    assert d["split"] == "holdout" and d["candidate_status"] == "needs_confirmation"
    assert d["doc_shape_guess"] == "笔试卷"
    assert d["window_start_line"] <= d["window_end_line"] <= d["n_lines"]
    sheet = json.loads(ws.read_text(encoding="utf-8"))
    assert sheet["docs"][dh]["lines"][0]["line_no"] == d["window_start_line"]
    assert sheet["docs"][dh]["lines"][-1]["line_no"] == d["window_end_line"]
    assert "q_line_start" not in json.dumps(sheet["docs"][dh]["lines"], ensure_ascii=False)


def test_guard_out_path_refuses_frozen_overwrite_and_allows_force(tmp_path):
    out = tmp_path / "holdout_v1.json"
    out.write_text("{}", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"datasets": {"h": {
        "path": str(out), "immutable": True}}}), encoding="utf-8")
    try:
        chunk_holdout.guard_out_path(out, manifest_path=manifest)
        raise AssertionError("expected FileExistsError")
    except FileExistsError as ex:
        assert "冻结" in str(ex)
    chunk_holdout.guard_out_path(out, force=True, manifest_path=manifest)
    other = tmp_path / "other.json"
    other.write_text("{}", encoding="utf-8")
    chunk_holdout.guard_out_path(other, manifest_path=manifest)
    # 默认冻结路径即使 manifest 缺失也不得被静默覆盖
    if chunk_holdout.OUT_FILE.exists():
        try:
            chunk_holdout.guard_out_path(chunk_holdout.OUT_FILE,
                                         manifest_path=tmp_path / "none.json")
            raise AssertionError("expected FileExistsError for default OUT_FILE")
        except FileExistsError:
            pass


def test_cli_missing_dev_seed_fails(tmp_path):
    try:
        chunk_holdout.main(["--db", str(tmp_path / "kb.sqlite"),
                            "--corpus-root", str(tmp_path),
                            "--dev-seed", str(tmp_path / "nope.json"),
                            "--out", str(tmp_path / "o.json"),
                            "--worksheet", str(tmp_path / "w.json")])
        raise AssertionError("expected SystemExit")
    except SystemExit as ex:
        assert ex.code == 2
