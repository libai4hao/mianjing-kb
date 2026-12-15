# -*- coding: utf-8 -*-
"""检索文本归一：康熙部首 / CJK 兼容汉字 → 规范汉字。

为什么需要（2026-12-15 评审 P0 补充发现）：
OCR 与部分 PDF 抽出的正文用的是康熙部首码位（U+2E80–U+2FDF）与 CJK 兼容汉字
（U+F900–U+FAFF），例如"在⺴络7层协议中""说⼀下 GET 和 POST 的区别"。生产检索库
19,689 题里有 2,207 题（11.21%）的题干或答案含这类字符，而：
- FTS5 trigram 建在原始文本上，用户按规范汉字输入"网络""一下"永远匹配不到；
- bge-small-zh 的词表同样不认这些码位，向量通道一起失明；
- `q_norm_hash` 走的是全量 NFKC，所以**归一身份是对的、检索文本却是坏的**，
  两者口径不一致正是这类题在金标里"题还在、却召回不到"的原因。

为什么不做全量 NFKC：全量 NFKC 会把中文全角标点（，。（）？：）一并改成 ASCII，
检索变好但展示文本被破坏。这里只对"码位不同、字形相同"的部首块逐字符 NFKC，
标点、空白、其余字符一律不动。

索引侧（build_db 写 questions / questions_fts）与查询侧（search）必须用同一函数，
否则一边归一一边不归一，比不归一更糟。
"""
from __future__ import annotations

import re
import unicodedata

# 康熙部首 + CJK 部首补充 + CJK 兼容汉字
_RADICAL_RE = re.compile(r"[\u2e80-\u2fdf\uf900-\ufaff]")
_CACHE: dict[str, str] = {}


def _fold(match: re.Match) -> str:
    ch = match.group(0)
    hit = _CACHE.get(ch)
    if hit is None:
        folded = unicodedata.normalize("NFKC", ch)
        # 极少数部首没有兼容分解（NFKC 还原成自身），保留原字符，不做无意义替换
        hit = folded if folded != ch else ch
        _CACHE[ch] = hit
    return hit


def normalize_search_text(text: str | None) -> str:
    """检索/展示用文本归一；`None` 保持 `None`（不把空值变成空串）。"""
    if text is None:
        return None  # type: ignore[return-value]
    if not _RADICAL_RE.search(text):
        return text
    return _RADICAL_RE.sub(_fold, text)


def has_radical(text: str | None) -> bool:
    """是否仍含未归一的部首/兼容汉字（门禁与自检用）。"""
    return bool(text) and bool(_RADICAL_RE.search(text))
