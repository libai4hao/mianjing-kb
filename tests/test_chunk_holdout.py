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
    ws, we, rule = chunk_holdout._window_for(lines, [], 120)
    assert rule == "prefix" and (ws, we) == (1, 120)
    ws, we, rule = chunk_holdout._window_for(lines, [50, 90], 120)
    assert rule == "first_prediction_minus2" and (ws, we) == (48, 167)
    ws, we, rule = chunk_holdout._window_for(lines[:30], [5], 120)
    assert rule == "full_doc" and (ws, we) == (1, 30)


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
