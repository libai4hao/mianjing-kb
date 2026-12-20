# -*- coding: utf-8 -*-
"""chunk_regress fixtures 回归（S1 剩余部分）：仓库内合成样本 + 基线，CI 可跑。

真实语料回归（`docs.txt` + `baseline.json`）仍要台账和语料根，CI 跑不了；这里用
`eval/chunk_regress/fixtures/*.md` 合成样本兜住切题器的核心口径。基线由 `--make --force`
生成，改动切题行为必须有意识地重建基线。
"""
import json
from pathlib import Path

from mianjing_kb import chunk_regress as cr

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / cr.FIXTURE_DIR
BASELINE = REPO / cr.FIXTURE_BASELINE


def test_fixtures_baseline_covers_all_samples():
    assert FIXTURES.is_dir(), "缺少仓库内 fixture 目录"
    stems = {p.stem for p in FIXTURES.glob("*.md")}
    assert len(stems) >= 4, "fixtures 至少要有 4 篇，覆盖编号题/噪声/代码表格/粘连"
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert set(base["per_doc"]) == stems, "基线与 fixtures 文件不一致（改了样本要重建基线）"
    assert base["missing"] == 0
    assert base["total"]["questions"] > 0


def test_fixtures_regression_passes():
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    cur = cr.run_fixtures(FIXTURES)
    verdict = cr.compare(cur, base)
    assert verdict["verdict"] == "PASS", verdict["fails"]
    # 样本形态确实覆盖到了各自要盯的东西
    feats = [v["features"] for v in cur["per_doc"].values()]
    assert any(f["code_fences"] >= 2 for f in feats), "缺少代码块样本"
    assert any(f["table_rows"] >= 3 for f in feats), "缺少表格样本"
    assert any(f["no_qnum_ratio"] > 0 for f in feats), "缺少无题号问答样本"
    assert cur["total"]["empty_answers"] >= 1, "缺少空答案样本"
    assert cur["total"]["prod_questions"] > 0 and cur["structure_loss"] == 0


def test_fixture_bytes_are_line_ending_stable():
    """md_hash 按原始字节算：fixture 一旦被 git 转成 CRLF，基线跨平台就永远对不上。

    2026-12-11 起 CI 一直红在 md_hash 不符，根因就是 windows-latest 上 checkout 出 CRLF。
    守的是 .gitattributes 里 `eval/chunk_regress/fixtures/*.md -text` 这条规则。
    """
    for p in sorted(FIXTURES.glob("*.md")):
        assert b"\r\n" not in p.read_bytes(), (
            f"{p.name} 含 CRLF 换行：fixture 指纹会随平台漂移，检查 .gitattributes 是否生效")


def test_fixtures_gate_detects_question_count_drift():
    """题数漂移必须判 FAIL：fixtures 基线的意义就是让 CI 拦住切题行为变化。"""
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    base["total"]["questions"] += 5
    verdict = cr.compare(cr.run_fixtures(FIXTURES), base)
    assert verdict["verdict"] == "FAIL"
    assert any("questions" in f for f in verdict["fails"])


def test_fixtures_gate_detects_content_change():
    """样本内容被改（md_hash 不符）必须 FAIL，计数相同也不行。"""
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    first = next(iter(base["per_doc"]))
    base["per_doc"][first]["md_hash"] = "0000_1111_2222_3333"
    verdict = cr.compare(cr.run_fixtures(FIXTURES), base)
    assert verdict["verdict"] == "FAIL"
    assert any("md_hash" in f for f in verdict["fails"])


def test_fixtures_make_requires_force(tmp_path):
    """--make 不许顺手把基线变绿：没有 --force 直接退出码 2。"""
    assert cr.main(["--fixtures", "--make"]) == 2


def test_repo_fixtures_report_by_shape_buckets():
    """chunk_regress 按文档形态分层出数：分桶题数/文档数必须与总数闭合。"""
    cur = cr.run_fixtures(FIXTURES)
    by_shape = cur["by_shape"]
    assert sum(v["docs"] for v in by_shape.values()) == cur["docs"]
    assert sum(v["questions"] for v in by_shape.values()) == cur["total"]["questions"]
    assert sum(v["prod_questions"] for v in by_shape.values()) == cur["total"]["prod_questions"]
    assert all(v.get("shape") for k, v in cur["per_doc"].items() if not v.get("missing"))


def test_repo_fixtures_cover_qlist_gates_and_nested_answer_bullets():
    """脱敏 fixture 守住两类整篇题单门控：嵌套要点/答：后要点归答案，不新开题。"""
    from mianjing_kb import extract
    from mianjing_kb.chunker import chunk_v2

    bullets = FIXTURES / "fixture_qlist_bullets.md"
    vb = chunk_v2(extract.text_of(bullets))
    assert vb["qlist_mode"] is True
    assert [it["q"] for it in vb["items"]] == [
        "讲讲 HashMap 的底层实现原理", "Redis 持久化方式有哪些", "JVM 垃圾回收算法有哪些",
        "MySQL 索引为什么用 B+ 树", "线程池的核心参数有哪些", "TCP 三次握手的过程是什么",
    ]
    assert "数组加链表" in vb["items"][0]["a"] and "红黑树" in vb["items"][0]["a"]
    assert "第一次握手" in vb["items"][-1]["a"]
    assert all("全程自己讲了很多项目细节" not in it["q"] for it in vb["items"])

    colon = FIXTURES / "fixture_qlist_colon.md"
    vc = chunk_v2(extract.text_of(colon))
    assert vc["qlist_mode"] is True
    assert len(vc["items"]) == 5
    assert all(it["a"].startswith("答") for it in vc["items"])
