# -*- coding: utf-8 -*-
"""`scripts/l3_review.py`（L3 抽样标注清单）的用例：分档、代码噪声过滤、端到端落表。"""
import csv
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def l3():
    spec = importlib.util.spec_from_file_location("l3_review", REPO / "scripts" / "l3_review.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["l3_review"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_num_line_filters_code_and_unseparated(l3):
    assert l3.is_num_line("3.1 都⽤过哪些数据类型？分别介绍下使⽤场景？")
    assert l3.is_num_line("1、什么是 AQS")
    # 文档里粘贴的代码块（CSDN 的 [AppleScript] 段）不是题号
    assert not l3.is_num_line('3                 <dubbo:reference cluster="failback" />')
    # 没有分隔符的 "1 准备阶段" 不算编号行
    assert not l3.is_num_line("1 准备阶段")


def test_grade_three_buckets(l3):
    a_lines = [
        "开场白",
        "",
        "1. 用过哪些数据类型？",
        "",
        "2. 持久化机制",
        "",
        "String / Hash / List …",
        "",
        "3. AOF 与 RDB",
        "4. 下一个编号紧跟",
    ]
    assert l3.grade(a_lines, 2) == "A"          # 问号收尾
    assert l3.grade(a_lines, 4) == "B"          # 空行 + 非编号正文 → 自带答案段
    assert l3.grade(a_lines, 8) == "C"          # 紧接下一个编号 → 纯列举


def test_collect_end_to_end(l3, tmp_path):
    md = tmp_path / "fake-meituan.md"
    md.write_text(
        "# 面经\n\n## 3、Redis\n\n"
        "3.1 都⽤过哪些数据类型？分别介绍下使⽤场景？\n\n"
        "3.2 持久化机制，AOF、RDB具体区别有哪些？\n\n"
        "3.3 Redis Cluster 跟哨兵模式有什么区别吗？\n\n"
        "以上都聊了，还追问了主从同步。\n",
        encoding="utf-8",
    )
    rows, docs, blocks = l3.collect(tmp_path)
    # L3 修掉之后（2026-12-11）：`3.1/3.2/3.3` 带问号的层级子题已经是独立题，
    # 不再堆在标题题答案里——检测器在这里应当报 0，而不是继续报"被吞"。
    assert (docs, blocks) == (1, 0)
    assert rows == []

    # 仍然是"答案里的编号列举"（无问号收尾）的，检测器照旧抓得到
    md2 = tmp_path / "fake-list.md"
    md2.write_text(
        "# 面经\n\n## 3、Redis\n\n"
        "3.1 持久化机制\n\n"
        "RDB 是全量快照。\n\n"
        "3.2 主从同步\n\n"
        "全量 + 增量。\n",
        encoding="utf-8",
    )
    rows2, docs2, blocks2 = l3.collect(tmp_path)
    assert (docs2, blocks2) == (2, 1)
    assert [r["编号"] for r in rows2] == ["3.1", "3.2"]

    out = tmp_path / "out.csv"
    assert l3.main(["--root", str(tmp_path), "--out", str(out)]) == 0
    got = list(csv.DictReader(out.open(encoding="utf-8-sig")))
    assert len(got) == 2 and got[0]["标题题干"] == "Redis"   # 标题里的 "3、" 被剥掉
