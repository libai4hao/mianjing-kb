# -*- coding: utf-8 -*-
"""`scripts/golden_todo_csv.py`（金标清单 JSON ⇄ CSV）的用例：往返、前置校验、整批拒绝。"""
import csv
import importlib.util
import json
import sqlite3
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
    assert any("第 3 行：topic_gold 为空" in e for e in res["errors"])  # Excel 行号（表头第 1 行）
    assert gtc.to_json(sheet, src, tmp_path / "o.json", allow_partial=True)["filled"] == 1


def test_verdict_columns_round_trip_and_blind_hides_current(gtc, tmp_path):
    """三态列往返；盲标行不输出 current_*（标注时不应看到模型预测）。"""
    todo = _todo(3)
    todo["items"][2]["blind"] = True
    todo["items"][2]["current"] = None
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(todo, ensure_ascii=False), encoding="utf-8")
    sheet = tmp_path / "golden_todo.csv"
    gtc.to_csv(src, sheet)
    rows = list(csv.DictReader(sheet.open(encoding="utf-8-sig")))
    assert rows[0]["blind"] == "" and rows[2]["blind"] == "1"
    assert rows[0]["current_topic"] == "JVM"           # 非盲标给参照列
    assert rows[2]["current_topic"] == "" and rows[2]["current_qtype"] == ""

    rows[0]["topic_verdict"] = "agree"                 # agree 不用填 gold
    rows[1]["topic_verdict"] = "disagree"
    rows[1]["topic_gold"] = "Java基础"
    rows[2]["topic_gold"] = "Redis"                    # 盲标直接填 gold
    with sheet.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    res = gtc.to_json(sheet, src, tmp_path / "filled.json")
    assert res["ok"] and res["filled"] == 3
    items = json.loads((tmp_path / "filled.json").read_text(encoding="utf-8"))["items"]
    assert items[0]["topic_verdict"] == "agree" and items[0]["topic_gold"] == ""
    assert items[1]["topic_verdict"] == "disagree" and items[1]["topic_gold"] == "Java基础"
    assert items[2]["topic_verdict"] == "" and items[2]["topic_gold"] == "Redis"
    assert items[2]["blind"] is True


def test_blind_agree_and_bad_verdict_rejected(gtc, tmp_path):
    """盲标行 agree、verdict 取值非法 → 行级报错（回灌前拦住）。"""
    todo = _todo(2)
    todo["items"][1]["blind"] = True
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(todo, ensure_ascii=False), encoding="utf-8")
    sheet = tmp_path / "golden_todo.csv"
    gtc.to_csv(src, sheet)
    rows = list(csv.DictReader(sheet.open(encoding="utf-8-sig")))
    rows[0]["topic_verdict"] = "yes"                   # 非法取值
    rows[1]["topic_verdict"] = "agree"                 # 盲标不能 agree
    with sheet.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    res = gtc.to_json(sheet, src, tmp_path / "o.json")
    assert res["ok"] is False
    assert any("topic_verdict 非法" in e for e in res["errors"])
    assert any("盲标行不能 agree" in e for e in res["errors"])


def test_qtype_enum_matches_batch_label(gtc, tmp_path):
    """qtype 合法集必须与 `batch_label.QTYPES` 同值：两侧漂移会让合法 gold 被判非法。

    2026-12-14：本文件曾写死 `八股/场景/项目/手撕`——`算法`/`HR` 被拒、语料里根本不存在的
    `手撕` 反而放行，标注时 21 条 qtype 改判全部卡在 `--to-json` 这一关。
    """
    from mianjing_kb.batch_label import QTYPES as LOAD_QTYPES

    assert tuple(gtc.QTYPES) == tuple(LOAD_QTYPES)
    assert "手撕" not in gtc.QTYPES

    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(1), ensure_ascii=False), encoding="utf-8")
    sheet = tmp_path / "golden_todo.csv"
    gtc.to_csv(src, sheet)
    for qtype in ("算法", "HR"):            # 两条曾被误判非法的合法值
        _fill(sheet, {"h0": ("JVM", qtype, "3")})
        res = gtc.to_json(sheet, src, tmp_path / "o.json")
        assert res["ok"] is True, res["errors"]

    _fill(sheet, {"h0": ("JVM", "手撕", "3")})   # 只在前端提示集里存在的旧值 → 仍要拒
    res = gtc.to_json(sheet, src, tmp_path / "o.json")
    assert res["ok"] is False and "qtype_gold='手撕' 非法" in res["errors"][0]


def _make_db(path, labels):
    """造一个只有 questions 表的最小库：hash → (topic, qtype, difficulty)。"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE questions (q_norm_hash TEXT PRIMARY KEY, topic TEXT,"
                 " qtype TEXT, difficulty INTEGER)")
    conn.executemany("INSERT INTO questions VALUES (?,?,?,?)",
                     [(h, t, q, d) for h, (t, q, d) in labels.items()])
    conn.commit()
    conn.close()


def test_to_csv_uses_live_db_labels_and_reports_drift(gtc, tmp_path, monkeypatch):
    """参照列取库内值（docs/68 §9.3① 选 A）：表上看到的必须等于回灌时比对的。

    清单快照（JVM/八股/3）与库内（网络安全/场景/4）不一致时以库为准，
    漂移不吞掉——`drift` 给计数与 qid，供回灌报告留证。
    """
    db = tmp_path / "kb.sqlite"
    _make_db(db, {"h0": ("网络安全", "场景", 4), "h1": ("JVM", "八股", 3)})
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(), ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "sheet.csv"
    res = gtc.to_csv(src, out, db)
    rows = list(csv.DictReader(out.open(encoding="utf-8-sig")))
    assert res["current_source"] == "db" and res["drift"] == 1
    assert res["drift_qids"] == [1]                    # 只有 h0 漂移
    assert rows[0]["current_topic"] == "网络安全"       # 不是快照里的 JVM
    assert rows[0]["current_qtype"] == "场景"
    assert rows[0]["current_difficulty"] == "4"
    assert rows[1]["current_topic"] == "JVM"           # 未漂移的照抄库内值

    # 默认走 $KB_BUILD_DIR/kb.sqlite；库不存在时退回快照并写明
    monkeypatch.setenv("KB_BUILD_DIR", str(tmp_path))
    assert gtc.default_db_path() == db
    monkeypatch.setenv("KB_BUILD_DIR", str(tmp_path / "nope"))
    assert gtc.default_db_path() is None
    snap = gtc.to_csv(src, tmp_path / "snap.csv")
    assert snap["current_source"] == "snapshot" and snap["drift"] == 0
    assert list(csv.DictReader((tmp_path / "snap.csv").open(encoding="utf-8-sig")))[0][
        "current_topic"] == "JVM"


def test_to_csv_keeps_blind_rows_blank_even_with_db(gtc, tmp_path):
    """盲标行即使查得到库内值也不能写进表格（标注时不应看到预测）。"""
    db = tmp_path / "kb.sqlite"
    _make_db(db, {"h0": ("JVM", "八股", 3), "h1": ("Redis", "八股", 2)})
    todo = _todo()
    todo["items"][1]["blind"] = True
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(todo, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "sheet.csv"
    gtc.to_csv(src, out, db)
    rows = list(csv.DictReader(out.open(encoding="utf-8-sig")))
    assert rows[1]["blind"] == "1" and rows[1]["current_topic"] == ""
    assert rows[1]["current_qtype"] == "" and rows[1]["current_difficulty"] == ""


def test_cli_to_csv_with_db_flag(gtc, tmp_path, capsys):
    db = tmp_path / "kb.sqlite"
    _make_db(db, {"h0": ("Kafka", "八股", 3), "h1": ("Kafka", "八股", 3)})
    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(), ensure_ascii=False), encoding="utf-8")
    rc = gtc.main(["--to-csv", str(src), "--out", str(tmp_path / "o.csv"), "--db", str(db)])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["current_source"] == "db" and res["db_missing"] == 0
    rc = gtc.main(["--to-csv", str(src), "--out", str(tmp_path / "o2.csv"),
                   "--db", str(tmp_path / "absent.sqlite")])
    assert rc == 2                                     # 显式给的库不存在 → 直接报错，不静默退回


def test_to_csv_follows_load_row_when_hash_duplicated(gtc, tmp_path):
    """同 hash 多行时取"扫描到的第一行"（= golden_load 的 LIMIT 1），并把标签分叉报出来。

    生产库 21,436 行只有 12,162 个 hash（5,199 组重复），同一句题在不同文档下可能标了
    不同主题；参照列若取错行，表格里"看着对"、回灌却判错。
    """
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE questions (q_norm_hash TEXT, topic TEXT, qtype TEXT,"
                 " difficulty INTEGER)")
    conn.executemany("INSERT INTO questions VALUES (?,?,?,?)", [
        ("h0", "网络安全", "场景", 3),      # 第一行 = LIMIT 1 取到的那行
        ("h0", "安全性", "场景", 3),        # 同 hash 分叉
        ("h0", "安全性", "场景", 3),
        ("h1", "MySQL", "八股", 2),
        ("h1", "数据库", "八股", 2),
    ])
    conn.commit()
    conn.close()

    src = tmp_path / "golden_todo.json"
    src.write_text(json.dumps(_todo(), ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "sheet.csv"
    res = gtc.to_csv(src, out, db)
    rows = list(csv.DictReader(out.open(encoding="utf-8-sig")))
    assert rows[0]["current_topic"] == "网络安全"          # 跟随 LIMIT 1，不是"最后一行"
    assert res["dup_hash_groups"] == 2
    assert res["conflict_hash_groups"] == 2               # 两组标签都分叉
    assert res["conflict_hashes"] == ["h0", "h1"]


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


def test_verdict_enum_matches_batch_label(gtc):
    """verdict 合法集必须与 `batch_label.GOLDEN_VERDICTS` 同值（T97 后多一个 keep）。

    两侧各写一份枚举，T92 的 qtype 就是这么漂的：`keep` 只在 CSV 侧被拒，标注表里填了
    `keep` 的行会在 `--to-json` 整批失败，而错误信息只说"非法"，不指向"两侧不同步"。
    """
    from mianjing_kb.batch_label import GOLDEN_VERDICTS as LOAD_VERDICTS

    assert tuple(gtc.VERDICTS) == tuple(LOAD_VERDICTS)
    assert "keep" in gtc.VERDICTS
