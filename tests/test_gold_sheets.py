# -*- coding: utf-8 -*-
"""切题金标标注表（scripts/gold_sheets.py）：make / build / agree 与评分器闭环。"""
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from mianjing_kb import chunk_gold as cg
from mianjing_kb import chunk_regress, extract

REPO = Path(__file__).resolve().parents[1]
MD_LINES = ["# 题库", ""]
for _i in range(1, 21):
    MD_LINES += [f"## {_i}. 问题{_i}是什么？",
                 f"这是问题{_i}的答案正文，长度足够长以通过最小可见字符门槛检查。", ""]
MD = "\n".join(MD_LINES) + "\n"


def _load_script():
    spec = importlib.util.spec_from_file_location("gold_sheets", REPO / "scripts" / "gold_sheets.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gold_sheets"] = mod
    spec.loader.exec_module(mod)
    return mod


def _line_of(lines, needle):
    return next(i for i, ln in enumerate(lines, 1) if needle in ln)


def _fixture(tmp_path, window=None, with_empty=False, md=None):
    """最小语料 + 只读库 + 清单；返回 (mod, manifest, sheets, lines, 关键行号)。"""
    mod = _load_script()
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir(parents=True, exist_ok=True)
    (md_dir / "a.md").write_text(md or MD, encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents "
                 "(doc_hash TEXT, category TEXT, collection TEXT, status TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('dh1', '题库', 'c', 'processed')")
    conn.execute("INSERT INTO document_products VALUES ('dh1', 'a.md')")
    if with_empty:
        (md_dir / "e.md").write_text("", encoding="utf-8")
        conn.execute("INSERT INTO source_documents VALUES ('e1', '教程', 'c', 'processed')")
        conn.execute("INSERT INTO document_products VALUES ('e1', 'e.md')")
    conn.commit()
    conn.close()

    raw = (md_dir / "a.md").read_bytes()
    prod = extract.text_of(md_dir / "a.md")
    lines = prod.splitlines()
    ws, we = window or (1, len(lines))
    q1, q2 = _line_of(lines, "问题1是什么"), _line_of(lines, "问题2是什么")
    key = {"q1": q1, "a1": _line_of(lines, "问题1的答案"), "q2": q2,
           "a2": _line_of(lines, "问题2的答案"), "n_lines": len(lines)}
    docs = {"dh1": {
        "doc_hash": "dh1", "category": "题库", "split": "holdout", "status": "ok",
        "candidate_status": "needs_confirmation", "doc_shape_guess": "编号题库",
        "md_sha256": chunk_regress._digest(raw), "text_sha256": cg._digest_text(prod),
        "n_lines": len(lines), "window_start_line": ws, "window_end_line": we,
        "window_rule": "full_doc" if (ws, we) == (1, len(lines)) else "hash_seeded"}}
    if with_empty:
        docs["e1"] = {
            "doc_hash": "e1", "category": "教程", "split": "holdout", "status": "ok",
            "candidate_status": "needs_confirmation", "doc_shape_guess": "教程叙述",
            "md_sha256": chunk_regress._digest((md_dir / "e.md").read_bytes()),
            "text_sha256": cg._digest_text(""), "n_lines": 0,
            "window_start_line": None, "window_end_line": None,
            "window_rule": "empty_text", "empty_text": True}
    manifest = tmp_path / "holdout_seed_v2.json"
    manifest.write_text(json.dumps({"schema": 1, "split": "holdout", "docs": docs},
                                   ensure_ascii=False), encoding="utf-8")
    return mod, manifest, tmp_path / "sheets" / "a", lines, key


def _run(mod, cmd, manifest, sheets, *extra, db=None, corpus=None):
    argv = [cmd, "--manifest", str(manifest), "--sheets", str(sheets),
            "--db", str(db or manifest.parent / "kb.sqlite"),
            "--corpus-root", str(corpus or manifest.parent), *extra]
    return mod.main(argv)


def _annotate(mod, sheet: Path, marks: dict, shape="编号题库", done="yes"):
    out = []
    for row in sheet.read_text(encoding="utf-8-sig").split("\n"):
        if row.startswith("# shape:"):
            row = f"# shape: {shape}"
        elif row.startswith("# done:"):
            row = f"# done: {done}"
        m = mod.ROW.match(row)
        if m and not row.startswith("#") and int(m.group(2)) in marks:
            no = int(m.group(2))
            row = f"{marks[no]:<8}|{no:6}| {m.group(3)}"
        out.append(row)
    sheet.write_text("\n".join(out), encoding="utf-8")


def test_make_creates_sheets_and_never_overwrites(tmp_path, capsys):
    mod, manifest, sheets, lines, key = _fixture(tmp_path)
    assert _run(mod, "make", manifest, sheets) == 0
    sheet = sheets / "dh1.txt"
    text = sheet.read_text(encoding="utf-8-sig")
    assert "# done: no" in text and mod.BEGIN in text and mod.END in text
    assert "问题1是什么" in text and "line_start" not in text and "pred" not in text
    sheet.write_text(text + "# 已有标注不覆盖\n", encoding="utf-8")
    assert _run(mod, "make", manifest, sheets) == 0
    assert sheet.read_text(encoding="utf-8").endswith("# 已有标注不覆盖\n")
    assert "新建 0 张" in capsys.readouterr().out


def test_build_to_gold_scores_with_existing_scorer(tmp_path, monkeypatch):
    mod, manifest, sheets, lines, key = _fixture(tmp_path)
    assert _run(mod, "make", manifest, sheets) == 0
    sheet = sheets / "dh1.txt"
    _annotate(mod, sheet, {key["q1"]: "Q", key["a1"]: "E", key["q2"]: "QN"})
    out = tmp_path / "holdout_v2.json"
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "tester") == 0
    gold = json.loads(out.read_text(encoding="utf-8"))
    assert gold["schema"] == cg.SCHEMA_VERSION and gold["annotation_kind"] == "gold"
    assert gold["partial"] is False and gold["annotator"] == "tester"
    meta = gold["docs"]["dh1"]
    assert meta["doc_shape"] == "编号题库" and meta["split"] == "holdout"
    assert meta["window_start_line"] == 1 and meta["window_end_line"] == key["n_lines"]
    assert gold["items"] == [
        {"doc_hash": "dh1", "q_line_start": key["q1"], "a_end_line": key["a1"],
         "unit_type": "question", "is_question": 1},
        {"doc_hash": "dh1", "q_line_start": key["q2"], "a_end_line": None,
         "unit_type": "question", "is_question": 1},
    ]
    preds = [
        {"seq": 1, "line_start": key["q1"], "col_start": 1, "line_end": key["a1"],
         "q": "问题1", "a_nonempty": True},
        {"seq": 2, "line_start": key["q2"], "col_start": 1, "line_end": key["q2"],
         "q": "问题2", "a_nonempty": False},
    ]
    monkeypatch.setattr(cg, "predict_lines", lambda _text: preds)
    conn = cg._ro_conn(tmp_path / "kb.sqlite")
    try:
        res = cg.score_gold(gold, conn, tmp_path)
    finally:
        conn.close()
    s = res["summary"]
    assert s["docs_scored"] == 1 and s["n_gold"] == 2 and s["matched"] == 2
    assert s["precision"] == 1.0 and s["recall"] == 1.0
    assert res["per_doc"]["dh1"]["f1"] == 1.0
    assert s["boundary_checked"] == 2 and s["boundary_exact"] == 2 and s["ghost_answer"] == 0


def test_build_reports_bad_sheets_without_output(tmp_path, capsys):
    mod, manifest, sheets, lines, key = _fixture(tmp_path)
    assert _run(mod, "make", manifest, sheets) == 0
    sheet = sheets / "dh1.txt"
    out = tmp_path / "gold.json"

    # 漏收尾：Q 之后没有 E
    _annotate(mod, sheet, {key["q1"]: "Q"})
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t") == 1
    assert "缺 E 或应标 QN" in capsys.readouterr().err and not out.exists()

    # 误改正文
    _annotate(mod, sheet, {key["q1"]: "Q", key["a1"]: "E"})
    txt = sheet.read_text(encoding="utf-8")
    sheet.write_text(txt.replace("问题1是什么", "问题1是什么啊", 1), encoding="utf-8")
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t") == 1
    assert "正文或行号被改动" in capsys.readouterr().err and not out.exists()

    # 删行（先删掉被改过正文的表，重新生成一份干净的）
    sheet.unlink()
    assert _run(mod, "make", manifest, sheets) == 0
    _annotate(mod, sheet, {key["q1"]: "Q", key["a1"]: "E"})
    txt = sheet.read_text(encoding="utf-8")
    bad_line = next(ln for ln in txt.split("\n") if f"|{key['q2']:6}|" in ln)
    sheet.write_text(txt.replace(bad_line + "\n", ""), encoding="utf-8")
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t") == 1
    assert "窗口内有行被删除" in capsys.readouterr().err and not out.exists()


def test_build_rejects_question_outside_window(tmp_path, capsys):
    mod, manifest, sheets, lines, key = _fixture(tmp_path)
    # 用窄窗口清单：只把第 2 题所在行标进窗口外
    docs = json.loads(manifest.read_text(encoding="utf-8"))
    docs["docs"]["dh1"]["window_start_line"] = key["q1"]
    docs["docs"]["dh1"]["window_end_line"] = key["a1"]
    manifest.write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")
    assert _run(mod, "make", manifest, sheets) == 0
    mod_sheet = sheets / "dh1.txt"
    _annotate(mod, mod_sheet, {key["q1"]: "Q", key["a1"]: "E", key["q2"]: "QE"})
    out = tmp_path / "gold.json"
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t") == 1
    assert "题干在窗口外" in capsys.readouterr().err and not out.exists()


def test_build_requires_all_done_and_partial_is_not_scorable(tmp_path, capsys, monkeypatch):
    mod, manifest, sheets, lines, key = _fixture(tmp_path, with_empty=True)
    assert _run(mod, "make", manifest, sheets) == 0
    assert not (sheets / "e1.txt").exists()          # 空文本零题样本不产标注表
    sheet = sheets / "dh1.txt"
    _annotate(mod, sheet, {key["q1"]: "Q", key["a1"]: "E"})
    out = tmp_path / "gold.json"

    # 未标完（done: no）→ 拒绝
    _annotate(mod, sheet, {}, done="no")
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t") == 1
    assert "未标完" in capsys.readouterr().err and not out.exists()

    # --partial 只出试算集；评分器必须拒绝
    _annotate(mod, sheet, {}, done="no")
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t",
                "--partial") == 0
    gold = json.loads(out.read_text(encoding="utf-8"))
    assert gold["partial"] is True and "dh1" not in gold["docs"] and "e1" in gold["docs"]
    assert gold["docs"]["e1"]["empty_text"] is True
    assert gold["docs"]["e1"]["window_start_line"] is None
    try:
        cg.score_gold(gold, None, tmp_path)
        raise AssertionError("expected ValueError for partial gold")
    except ValueError as ex:
        assert "partial" in str(ex)

    # 标完 + 空文本样本：空文本按显式零窗口收入，评分器计 docs_empty
    out2 = tmp_path / "gold_full.json"
    _annotate(mod, sheet, {key["q1"]: "Q", key["a1"]: "E"})
    assert _run(mod, "build", manifest, sheets, "--out", str(out2), "--annotator", "t") == 0
    gold2 = json.loads(out2.read_text(encoding="utf-8"))
    assert set(gold2["docs"]) == {"dh1", "e1"} and gold2["partial"] is False
    assert "annotator" in gold2 and gold2["docs"]["e1"]["empty_text"] is True
    monkeypatch.setattr(cg, "predict_lines", lambda _text: [])
    conn = cg._ro_conn(tmp_path / "kb.sqlite")
    try:
        res = cg.score_gold(gold2, conn, tmp_path)
    finally:
        conn.close()
    assert res["summary"]["docs_empty"] == 1 and res["per_doc"]["e1"]["empty_text"] is True

    # 不覆盖已生成的 gold 文件
    assert _run(mod, "build", manifest, sheets, "--out", str(out2), "--annotator", "t") == 1
    assert "拒绝覆盖" in capsys.readouterr().err


def test_agree_identical_and_divergent(tmp_path, capsys):
    mod, manifest, sheets_a, lines, key = _fixture(tmp_path)
    sheets_b = tmp_path / "sheets" / "b"
    assert _run(mod, "make", manifest, sheets_a) == 0
    assert _run(mod, "make", manifest, sheets_b) == 0
    for d in (sheets_a, sheets_b):
        _annotate(mod, d / "dh1.txt", {key["q1"]: "Q", key["a1"]: "E", key["q2"]: "QE"})
    assert mod.main(["agree", "--manifest", str(manifest), "--sheets", str(sheets_a),
                     "--other", str(sheets_b), "--db", str(tmp_path / "kb.sqlite"),
                     "--corpus-root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "1 篇；" in out and "F1=1.000" in out and "答案终点一致率=1.000" in out

    # 形态填得不一样 → 一致性不通过（doc_shape 也要对齐）
    _annotate(mod, sheets_b / "dh1.txt", {key["q1"]: "Q", key["a1"]: "E", key["q2"]: "QE"},
              shape="标题问答")
    assert mod.main(["agree", "--manifest", str(manifest), "--sheets", str(sheets_a),
                     "--other", str(sheets_b), "--db", str(tmp_path / "kb.sqlite"),
                     "--corpus-root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "形态 编号题库≠标题问答" in out and "形态不一致 1 篇" in out

    # 改一处答案终点 → 报告分歧并以非 0 退出
    _annotate(mod, sheets_b / "dh1.txt", {key["q1"]: "QN", key["a1"]: "", key["q2"]: "QE"})
    assert mod.main(["agree", "--manifest", str(manifest), "--sheets", str(sheets_a),
                     "--other", str(sheets_b), "--db", str(tmp_path / "kb.sqlite"),
                     "--corpus-root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert f"分歧行 [{key['q1']}]" in out and "答案终点一致率=0.500" in out

    # 同一目录对比无意义，直接拒绝
    assert mod.main(["agree", "--manifest", str(manifest), "--sheets", str(sheets_a),
                     "--other", str(sheets_a), "--db", str(tmp_path / "kb.sqlite"),
                     "--corpus-root", str(tmp_path)]) == 2


def test_make_refuses_sheets_outside_build_inside_repo(tmp_path, capsys, monkeypatch):
    mod, manifest, _sheets, lines, key = _fixture(tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)     # tmp_path 当作仓库根
    bad = tmp_path / "sheets_tracked"
    assert _run(mod, "make", manifest, bad) == 2
    assert "build" in capsys.readouterr().err and not bad.exists()
    ok = tmp_path / "build" / "gold" / "a"
    assert _run(mod, "make", manifest, ok) == 0 and (ok / "dh1.txt").exists()
    with pytest.raises(SystemExit) as ex:
        _run(mod, "make", manifest, ok, "--before", "-1")
    assert ex.value.code == 2


def _multi_q_md(order: str = "12") -> str:
    ans = {"1": "这是问题1的答案正文，长度足够长以通过最小可见字符门槛检查。"
               "补充说明：线程池可以复用线程、降低创建与销毁开销，并按需控制并发度。",
           "2": "这是问题2的答案正文，长度足够长以通过最小可见字符门槛检查。"
               "补充说明：内存分配器按大小分级管理，减少碎片并提高分配效率。"}
    return "\n".join(["# 题库", "", "1. 问题1是什么？2. 问题2是什么？", ans[order[0]], ans[order[1]], ""]) + "\n"


def test_same_line_multi_question_fifo_and_explicit_e(tmp_path, capsys):
    # 答案按阅读顺序结束：E 默认收最早那题
    mod, manifest, sheets, lines, key = _fixture(tmp_path / "fifo", md=_multi_q_md("12"))
    assert key["q1"] == key["q2"] == 3 and key["a1"] == 4 and key["a2"] == 5
    c1 = lines[key["q1"] - 1].index("问题1") + 1
    c2 = lines[key["q1"] - 1].index("问题2") + 1
    assert _run(mod, "make", manifest, sheets) == 0
    sheet = sheets / "dh1.txt"
    _annotate(mod, sheet, {key["q1"]: f"Q@{c1} Q@{c2}", key["a1"]: "E", key["a2"]: "E"})
    out = tmp_path / "fifo" / "gold.json"
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t") == 0
    items = json.loads(out.read_text(encoding="utf-8"))["items"]
    assert [(i["q_line_start"], i["q_col_start"], i["a_end_line"]) for i in items] == [
        (3, c1, 4), (3, c2, 5)]
    assert "标记写在每行第一个 | 之前" in sheet.read_text(encoding="utf-8-sig")

    # 答案不是同序结束：用 E@列号 指定给哪题收尾
    mod2, man2, sheets2, lines2, key2 = _fixture(tmp_path / "order", md=_multi_q_md("21"))
    d1 = lines2[key2["q1"] - 1].index("问题1") + 1
    d2 = lines2[key2["q1"] - 1].index("问题2") + 1
    assert _run(mod2, "make", man2, sheets2) == 0
    sheet2 = sheets2 / "dh1.txt"
    _annotate(mod2, sheet2, {3: f"Q@{d1} Q@{d2}", 4: f"E@{d2}", 5: f"E@{d1}"})
    out2 = tmp_path / "order" / "gold.json"
    assert _run(mod2, "build", man2, sheets2, "--out", str(out2), "--annotator", "t") == 0
    items2 = json.loads(out2.read_text(encoding="utf-8"))["items"]
    assert [(i["q_col_start"], i["a_end_line"]) for i in items2] == [(d1, 5), (d2, 4)]

    # E@列号 对不上未收尾的题 → 报错且不产出
    _annotate(mod2, sheet2, {3: f"Q@{d1} Q@{d2}", 4: f"E@{d2 + 100}", 5: f"E@{d1}"})
    out3 = tmp_path / "order" / "bad.json"
    assert _run(mod2, "build", man2, sheets2, "--out", str(out3), "--annotator", "t") == 1
    assert "对不上未收尾的题的列号" in capsys.readouterr().err and not out3.exists()


def test_same_line_multi_question_missing_e_still_caught(tmp_path, capsys):
    md = (_multi_q_md("12").rstrip("\n") + "\n\n## 第三题是什么？\n"
          "这是第三题的答案正文，长度足够长以通过最小可见字符门槛检查。补充说明：继续补充一些正文字数。\n")
    mod, manifest, sheets, lines, key = _fixture(tmp_path, md=md)
    c1 = lines[key["q1"] - 1].index("问题1") + 1
    c2 = lines[key["q1"] - 1].index("问题2") + 1
    q3 = _line_of(lines, "第三题是什么")
    assert _run(mod, "make", manifest, sheets) == 0
    sheet = sheets / "dh1.txt"
    # 只给第一题 E，第二题没 E 就开下一题 → 必须报缺 E（不能静默错绑）
    _annotate(mod, sheet, {3: f"Q@{c1} Q@{c2}", 4: "E", q3: "QN"})
    out = tmp_path / "gold.json"
    assert _run(mod, "build", manifest, sheets, "--out", str(out), "--annotator", "t") == 1
    err = capsys.readouterr().err
    assert "3: 缺 E 或应标 QN" in err and not out.exists()
