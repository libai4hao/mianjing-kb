# -*- coding: utf-8 -*-
"""`scripts/golden_todo_csv.py`（金标清单 JSON ⇄ CSV）的用例：往返、前置校验、整批拒绝。"""
import csv
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def gtc():
    spec = importlib.util.spec_from_file_location("golden_todo_csv",
                                                  REPO / "scripts" / "golden_todo_csv.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["golden_todo_csv"] = mod
    spec.loader.exec_module(mod)
    return mod


def _todo(n=2):
    return {"sampled": n, "items": [
        {"qid": 1 + i, "q_norm_hash": f"h{i}", "q_text": f"题 {i}\n第二行",
         "a_text": "答", "source_dir": "真题",
         "current": {"topic": "JVM", "qtype": "八股", "difficulty": 3},
         "topic_gold": "", "qtype_gold": "", "difficulty_gold": None}
        for i in range(n)]}


def _fill(csv_path, values):
    """按 q_norm_hash 改表格里的 gold 三列并写回。"""
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8-sig")))
    for r in rows:
        g = values.get(r["q_norm_hash"])
        if g:
            r["topic_gold"], r["qtype_gold"], r["difficulty_gold"] = g
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def test_split_into_batches_and_merge_back(gtc, tmp_path):
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(7), ensure_ascii=False), encoding="utf-8")
    dir_ = tmp_path / "batches"
    res = gtc.to_csv_batches(src, dir_, 3)
    assert res["ok"] and res["batches"] == 3 and res["rows"] == 7
    assert [f["rows"] for f in res["files"]] == [3, 3, 1]
    assert [(f["from"], f["to"]) for f in res["files"]] == [(1, 3), (4, 6), (7, 7)]

    names = sorted(p.name for p in dir_.glob("*.csv"))
    assert names == ["golden_todo-01.csv", "golden_todo-02.csv", "golden_todo-03.csv"]  # 名字可排序
    hashes = []
    for p in dir_.glob("*.csv"):
        assert p.read_bytes().startswith(b"\xef\xbb\xbf")      # 每批同样能被 Excel 直开
        hashes += [r["q_norm_hash"] for r in csv.DictReader(p.open(encoding="utf-8-sig"))]
    assert sorted(hashes) == [f"h{i}" for i in range(7)]       # 不丢、不重、顺序不乱

    # 逐批填，再按目录一次合并
    for i, p in enumerate(sorted(dir_.glob("*.csv"))):
        _fill(p, {h: ("JVM", "八股", str(1 + (i % 5))) for h in
                  [r["q_norm_hash"] for r in csv.DictReader(p.open(encoding="utf-8-sig"))]})
    out = tmp_path / "filled.json"
    res = gtc.to_json(dir_, src, out)
    assert res["ok"] and res["filled"] == 7 and res["sheets"] == 3
    items = json.loads(out.read_text(encoding="utf-8"))["items"]
    assert all(it["topic_gold"] == "JVM" for it in items)
    assert [it["q_norm_hash"] for it in items] == [f"h{i}" for i in range(7)]   # 原顺序


def test_merge_rejects_dup_or_unfilled_across_batches(gtc, tmp_path):
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(4), ensure_ascii=False), encoding="utf-8")
    dir_ = tmp_path / "batches"
    gtc.to_csv_batches(src, dir_, 2)
    files = sorted(dir_.glob("*.csv"))

    # 跨批重复：把第二批第一行的 hash 改成第一批第一行的
    rows = list(csv.DictReader(files[1].open(encoding="utf-8-sig")))
    rows[0]["q_norm_hash"] = "h0"
    with files[1].open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    res = gtc.to_json(dir_, src, tmp_path / "o.json", allow_partial=True)
    assert res["ok"] is False and "重复" in res["errors"][0]
    assert "golden_todo-02.csv" in res["errors"][0]            # 报错带文件名，能定位到哪一批


def test_round_trip_keeps_identity_and_fills_gold(gtc, tmp_path):
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(), ensure_ascii=False), encoding="utf-8")
    sheet = tmp_path / "golden_todo.csv"
    assert gtc.to_csv(src, sheet)["rows"] == 2

    raw = sheet.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")          # Excel 直开不乱码
    rows = list(csv.DictReader(sheet.open(encoding="utf-8-sig")))
    assert rows[0]["topic_gold"] == ""              # 不预填，避免自评
    assert rows[0]["q_text"] == "题 0 第二行"        # 多行压单行
    assert rows[0]["current_topic"] == "JVM"        # 参照列

    _fill(sheet, {"h0": ("JVM", "八股", "4"), "h1": ("JVM", "", "")})
    out = tmp_path / "filled.json"
    res = gtc.to_json(sheet, src, out)
    assert res["ok"] and res["filled"] == 2
    items = json.loads(out.read_text(encoding="utf-8"))["items"]
    assert items[0]["topic_gold"] == "JVM" and items[0]["difficulty_gold"] == 4
    assert items[1]["topic_gold"] == "JVM" and items[1]["difficulty_gold"] is None
    assert items[0]["q_text"] == "题 0\n第二行"      # 原文照抄，不是表格里的压缩版
    assert items[0]["a_text"] == "答"


def test_unfilled_row_rejects_whole_batch(gtc, tmp_path):
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(), ensure_ascii=False), encoding="utf-8")
    sheet = tmp_path / "golden_todo.csv"
    gtc.to_csv(src, sheet)
    _fill(sheet, {"h0": ("JVM", "八股", "3")})       # 只填一行

    res = gtc.to_json(sheet, src, tmp_path / "o.json")
    assert res["ok"] is False
    assert "第 3 行：topic_gold 为空" in res["errors"]   # Excel 行号（表头第 1 行）
    assert gtc.to_json(sheet, src, tmp_path / "o.json", allow_partial=True)["filled"] == 1


def test_bad_values_and_foreign_hash_rejected(gtc, tmp_path):
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(1), ensure_ascii=False), encoding="utf-8")
    sheet = tmp_path / "golden_todo.csv"
    gtc.to_csv(src, sheet)
    _fill(sheet, {"h0": ("JVM", "八股", "9")})       # difficulty 越界
    res = gtc.to_json(sheet, src, tmp_path / "o.json")
    assert res["ok"] is False and "difficulty_gold='9' 非法" in res["errors"][0]

    _fill(sheet, {"h0": ("JVM", "面试", "3")})        # qtype 不在词表
    assert gtc.to_json(sheet, src, tmp_path / "o.json")["ok"] is False

    rows = list(csv.DictReader(sheet.open(encoding="utf-8-sig")))
    rows[0]["q_norm_hash"] = "deadbeef"              # 表格与清单不同版本
    with sheet.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    res = gtc.to_json(sheet, src, tmp_path / "o.json")
    assert res["ok"] is False and "不在 --src 清单中" in res["errors"][0]
