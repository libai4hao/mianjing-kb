# -*- coding: utf-8 -*-
"""检索文本归一：CJK 部首（补充/康熙）与 CJK 兼容汉字 → 规范汉字。

为什么需要（2026-12-15 评审 P0 补充发现）：
OCR 与部分 PDF 抽出的正文用的是部首码位与 CJK 兼容汉字，例如"在⺴络7层协议中"
"说⼀下 GET 和 POST 的区别"。生产检索库 19,689 题里有 2,207 题（11.21%）的题干或
答案含这类字符，而：
- FTS5 trigram 建在原始文本上，用户按规范汉字输入"网络""一下"永远匹配不到；
- bge-small-zh 的词表同样不认这些码位，向量通道一起失明；
- `q_norm_hash` 走的是全量 NFKC，所以**归一身份是对的、检索文本却是坏的**，
  两者口径不一致正是这类题在金标里"题还在、却召回不到"的原因。

两条归一通道（缺一不可，2026-12-15 refresh 后实测）：
1. **NFKC**：康熙部首（U+2F00–U+2FDF）与 CJK 兼容汉字（U+F900–U+FAFF）有兼容分解，
   逐字符 NFKC 即可还原。
2. **显式映射表**：CJK 部首补充（U+2E80–U+2EFF）**没有兼容分解**（NFKC 还原成自身），
   只能查表。首版只做了 NFKC，refresh 后实测仍残留 4,409 个字符 / 24 个码位
   （⻚⻓⻅⻉⻔⻋⻛⻢⻜…），本版补上。

为什么不做全量 NFKC：全量 NFKC 会把中文全角标点（，。（）？：）一并改成 ASCII，
检索变好但展示文本被破坏。这里只处理"码位不同、字形相同"的部首块，
标点、空白、其余字符一律不动。

映射表的来源与保守原则：
- `_RADICAL_MAP` 中标 Unicode 官方的是 `CJKRadicals.txt`（Unicode 18.0）给出的
  "部首字符 → 由该部首单独构成的统一汉字"，逐条照抄，未做推断。
- 标"语料核对"的是按 Unicode 字符名 + 生产语料上下文逐条验证过的补充块字符
  （⺴→网、⻄→西、⻆→角、⺫→目、⺠→民、⻘→青、⻣→骨、⻝→食、⺩→王）。
- **歧义码位按语料证据定夺**：`⺩`(U+2EA9，Unicode 名 CJK RADICAL JADE→玉) 的字形与"王"重合。
  2026-12-15 逐条核对了线上全部 9 处出现，**全部**是扑克牌题里的"小王/大王"（"一副牌由54张组成…小⺩1张，
  大⺩1张""不含大小⺩"），没有一处是玉，故映射为 **王**。若将来语料里出现真正的玉部首文本，这条映射会改错——
  真遇到了再改成按上下文判定或回退。
- **仍然不映射** `⺓`(U+2E93，Unicode 名 CJK RADICAL THREAD→糸)：线上只有 1 处，
  出现在"什⺓帽子"里（原文显然是"什么帽子"），但这是 **OCR 误识**而不是部首变体，
  归一器修不了 OCR；按 Unicode 语义映射成"糸"会把原文改成另一个字。

索引侧（build_db 写 questions / questions_fts）与查询侧（search）必须用同一函数，
否则一边归一一边不归一，比不归一更糟。
"""
from __future__ import annotations

import re
import unicodedata

# CJK 部首补充 + 康熙部首 + CJK 兼容汉字
_RADICAL_RE = re.compile(r"[\u2e80-\u2fdf\uf900-\ufaff]")

# CJK 部首补充（U+2E80–U+2EFF）没有 NFKC 分解，必须显式映射。
# 值统一写成码位，注释里给字形，便于人工核对。
_RADICAL_MAP: dict[str, str] = {
    # —— Unicode CJKRadicals.txt（18.0）：部首字符 → 由该部首单独构成的统一汉字 ——
    "\u2ea6": "\u4e2c",  # ⺦ → 丬
    "\u2eb0": "\u7e9f",  # ⺰ → 纟
    "\u2ec5": "\u89c1",  # ⻅ → 见
    "\u2ec8": "\u8ba0",  # ⻈ → 讠
    "\u2ec9": "\u8d1d",  # ⻉ → 贝
    "\u2ecb": "\u8f66",  # ⻋ → 车
    "\u2ed0": "\u9485",  # ⻐ → 钅
    "\u2ed3": "\u957f",  # ⻓ → 长
    "\u2ed4": "\u95e8",  # ⻔ → 门
    "\u2ed9": "\u97e6",  # ⻙ → 韦
    "\u2eda": "\u9875",  # ⻚ → 页
    "\u2edb": "\u98ce",  # ⻛ → 风
    "\u2edc": "\u98de",  # ⻜ → 飞
    "\u2ee0": "\u9963",  # ⻠ → 饣
    "\u2ee2": "\u9a6c",  # ⻢ → 马
    "\u2ee5": "\u9c7c",  # ⻥ → 鱼
    "\u2ee6": "\u9e1f",  # ⻦ → 鸟
    "\u2ee7": "\u5364",  # ⻧ → 卤
    "\u2ee8": "\u9ea6",  # ⻨ → 麦
    "\u2ee9": "\u9ec4",  # ⻩ → 黄
    "\u2eea": "\u9efe",  # ⻪ → 黾
    "\u2eeb": "\u6589",  # ⻫ → 斉
    "\u2eec": "\u9f50",  # ⻬ → 齐
    "\u2eed": "\u6b6f",  # ⻭ → 歯
    "\u2eee": "\u9f7f",  # ⻮ → 齿
    "\u2eef": "\u7adc",  # ⻯ → 竝
    "\u2ef0": "\u9f99",  # ⻰ → 龙
    "\u2ef2": "\u4e80",  # ⻲ → 亀
    "\u2ef3": "\u9f9f",  # ⻳ → 龟
    # —— Unicode 字符名 + 生产语料上下文逐条核对（2026-12-15）——
    "\u2eb4": "\u7f51",  # ⺴ → 网（"在⺴络7层协议中""上⺴"）
    "\u2ec4": "\u897f",  # ⻄ → 西（"东⻄""巴⻄"）
    "\u2ec6": "\u89d2",  # ⻆ → 角（"协议⻆度"）
    "\u2eab": "\u76ee",  # ⺫ → 目（"⺫标""条⺫""⺫录"）
    "\u2ea0": "\u6c11",  # ⺠ → 民（"人⺠邮电出版社"）
    "\u2ed8": "\u9752",  # ⻘ → 青（"⻘云""⻘睐"）
    "\u2ee3": "\u9aa8",  # ⻣ → 骨（"多米诺⻣牌"）
    "\u2edd": "\u98df",  # ⻝ → 食（"⻝堂""小⻝品"）
    "\u2ea9": "\u738b",  # ⺩ → 王（见下方"歧义码位"说明：语料 9/9 是扑克牌"小王/大王"）
}

_CACHE: dict[str, str] = {}


def _fold(match: re.Match) -> str:
    ch = match.group(0)
    hit = _CACHE.get(ch)
    if hit is None:
        mapped = _RADICAL_MAP.get(ch)
        if mapped is not None:
            hit = mapped
        else:
            folded = unicodedata.normalize("NFKC", ch)
            # 没有兼容分解、也不在显式表里的部首保留原字符，不做无意义替换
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
    """是否仍含未归一的部首/兼容汉字（门禁与自检用）。

    注意：显式表刻意不覆盖 `⺓`(U+2E93) 这类歧义/OCR 误识码位，
    所以这个函数返回 True 不一定是缺陷，也可能是"按保守原则故意保留"。
    """
    return bool(text) and bool(_RADICAL_RE.search(text))
