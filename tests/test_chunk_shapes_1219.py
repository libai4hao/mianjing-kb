# -*- coding: utf-8 -*-
"""切题形态回归（12-19 复核包样本 01/03/08/11）。

已知缺陷用 xfail(strict=True) 标出：缺陷修好后 XPASS 会让测试变红，提醒你删掉 xfail 标记，
不会出现"修好了没人发现"或"回归了被 xfail 吞掉"。已通过的用例是防回退锁。

fixture 含第三方语料，放 tests/fixtures_private/shape_1219/（见 .gitignore，勿提交）；
目录不存在时整文件 skip。可用环境变量 MJ_SHAPE_FIXTURES 指向别处。
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path

import pytest

from mianjing_kb.chunker import chunk_v2
from mianjing_kb.extract import _strip_nonstructural_headings

FIX = Path(os.environ.get("MJ_SHAPE_FIXTURES") or Path(__file__).parent / "fixtures_private" / "shape_1219")
pytestmark = pytest.mark.skipif(not (FIX / "expected.json").exists(), reason="私有 fixture 不在本机")


def _prod_text(raw: str) -> str:
    """与 `extract.text_of` 对 md 的预处理一致：NFKC + 非题目型标题去 `#`（生产读文件不转 CRLF）。"""
    return _strip_nonstructural_headings(unicodedata.normalize("NFKC", raw or ""))


def _load(name):
    with open(FIX / name, encoding="utf-8", newline="") as f:   # 保留 CRLF，与生产抽取口径一致
        return f.read()


def _stems(name):
    return [it["q"] for it in chunk_v2(_prod_text(_load(name)))["items"]]


def _norm(s):
    """生产入库前题干已过 NFKC（，→,），期望值也要同口径比较。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s))


def _covered(expected_prefixes, stems):
    ns = [_norm(s) for s in stems]
    return [p for p in expected_prefixes if not any(n.startswith(_norm(p)[:10]) or _norm(p)[:10] in n for n in ns)]


EXP = json.loads((FIX / "expected.json").read_text(encoding="utf-8")) if (FIX / "expected.json").exists() else {}
F01, F03, F08, F11 = ("01_numbered_bold_pdf_cb913598.md", "03_heading_qa_inline_glue_4ab71adb.md",
                      "08_bullet_rounds_e30ca481.md", "11_fullwidth_colon_numbered_1a42ebca.md")


# ---------- 已通过：防回退锁 ----------

def test_03_all_heading_questions_present():
    missing = _covered(EXP[F03]["heading_stems"], _stems(F03))
    assert not missing, missing


def test_01_activemq_and_rabbitmq_sections_both_produce_items():
    stems = " ".join(_stems(F01))
    assert "activemq 的几种通信方式" in stems and "Basic.Reject" in stems


# ---------- 已知缺陷（strict xfail） ----------

def test_08_bullet_list_questions_recalled():
    stems = _stems(F08)
    exp = EXP[F08]["stems"]
    miss = _covered(exp, stems)
    assert len(miss) <= max(1, int(0.1 * len(exp))), f"漏 {len(miss)}/{len(exp)}: {miss[:5]}"
    ns = [_norm(s) for s in stems]
    hit = [n for n in EXP[F08]["non_questions"] if any(_norm(n)[:8] in s for s in ns)]
    assert not hit, f"叙述行被当成题: {hit}"


def test_11_fullwidth_colon_numbering_recalled():
    stems = _stems(F11)
    assert not _covered(EXP[F11]["stems"], stems)
    ns = [_norm(s) for s in stems]
    hit = [n for n in EXP[F11]["non_questions"] if any(_norm(n)[:8] in s for s in ns)]
    assert not hit, f"叙述行被当成题: {hit}"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="PDF 转 md 把 'N、题干' 粘在上一段答案末尾：题干带尾巴/代码碎片成题/答案段成题")
def test_03_inline_glued_questions_split_cleanly():
    stems = _stems(F03)
    bad = [s for s in stems if any(_norm(s).startswith(_norm(p)) for p in EXP[F03]["bad_stem_prefixes"])]
    assert not bad, bad
    assert not _covered(EXP[F03]["must_have_stems"], stems)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="跨页/跨行题干被切成碎片题（D1 续行回接未覆盖这两种形态）")
def test_01_no_fragment_stems():
    bad = [s for s in _stems(F01) if any(_norm(s).startswith(_norm(p)) for p in EXP[F01]["bad_stem_prefixes"])]
    assert not bad, bad
