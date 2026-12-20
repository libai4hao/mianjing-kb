# -*- coding: utf-8 -*-
"""chunker: 面经 md → 一题一块（纯函数 chunk(md_text)->dict，仅 stdlib）。

输出 schema
-----------
{
  "blocks": [
    {"qid": int|None, "q_text": str, "a_text": str,
     "style": "题号|标题|题号/续",
     "source_span": [start_char, end_char],   # 相对原文 md_text 的字符区间
     "icons": ["![alt](path)", ...]}         # 块内图片引用（占位图归属前一块）
  ],
  "leftovers": [{"span": [s, e], "why": str}]  # 未识别/剔除区域，原文一字不丢
  "dropped_qnos": [[s, e], ...]  # 疑似漏题：空行前置+题号前跳+无问句语义、未成题的行
}

规则（tests/fixtures 8 组与之对应）
----------------------------------
R1  题号必须原文存在：qid 取自行内数字/汉字数字（一、二…→1,2…），绝不生成。
R2  答案内编号列表不判新题：紧跟非空行的编号行视为上一题的列表项；
    空行后但编号不构成 last_qid+1 递进、也不满足"1. 分节重启/问号跳号"的，同样并入答案。
R3  代码块（``` 围栏）与表格行（| 开头）内部一律不切。
R4  目录行（点线+行尾页码）→ leftovers(why=目录行)，不产出题目。
R5  页眉页脚（第N页 / - N -）、文档头（# 一级标题）、来源引用块（> 开头）→ leftovers。
R6  每块 source_span 可回溯源文；blocks 与 leftovers 区间合并覆盖全文。
R7  块区间内的图片引用计入该块 icons（占位图天然归属前一个题块）。
R8  单题 > 1200 token 时按空行段落续切：续块 style 加 "/续"、qid 同原题、q_text=""
    （`chunk(split_long=False)` 可关闭；chunk_v2 用关闭模式，避免续并后 a_text/a_segs 错位）。
R9  标题粘连（"## 1. A…2. B"）：行内出现 n==qid+1 的编号时原地拆成两题。
R10 首题之前、无法归类的编号内容 → leftovers（绝不并入上一题）。

准确率增强（2026-11-20 重构，docs/37 已知缺陷修复，tests/test_chunker_accuracy.py）
------------------------------------------------------------------------------
D1 题干续行回接：题干以连接词/介词悬空结尾（的/和/与/在/是…），下一内容行是
   问句形态短行（≤60 字、非列表/题号/代码/答案引导）→ 续回题干，不另成假题；
   续行不进 a_text，span/a_segs 行映射保持精确。主通道与 _split_answers 同口径。
D2 代码碎片出口终检：chunk_v2 items 出口过 is_code_fragment，漏过行级判定的
   编号代码行（docx 无围栏形态）不产题；内容并入上一题答案、span 顺延可回溯。
D3 大题说明行（「综合大题（五道选两道，每题 10 分）」）→ 不产题、重置题号；
   答案列表状态不吞「空行前置 + 强提问语义行首（什么是/如何/为什么…）」的编号子题。

review2 结构修复移植（2026-11-20，tests/test_chunker_structure_regression.py）
------------------------------------------------------------------------------
S1 问句/任务语义（行首问词、句尾 吗/呢/哪N个方面、选择题空括号占位）优先于
   题号连续性；显式 Markdown 编号题头即使无问词也判题（答案小节/章节除外）。
S2 TOC：NFKC 兼容 ⽬录；无页码目录靠短大纲条目证据、遇正文 H1/H2 截断；
   层级题号首现后无答案且后文重复 → 局部目录 leftovers。
S3 真章节标题是硬边界：结束答案、重置题号，leftovers(章节标题) 参与 coverage 扣除。
S4 行内粘连层级题号拆虚拟行：前缀留父答案，新题从编号处开始，span 精确回溯。
S5 强证据题干续行（（implements）/class）？）从答案区收回题干，a_segs 同步裁剪。

精度闸（2026-11-25，tests/test_chunker_precision_rules.py；只降级无提问语义的成题路径）
------------------------------------------------------------------------------
P1 句中问号算显式问句（“线程池原理？各个参数的作用”）；问号前 <5 词字且无疑问代词的
   感叹式问号（“单点故障？不存在的”）不算；目录点线行不算。
P2 问号后的“答案：/答：/解析：”尾巴从题干摘出，放到答案区首行。
P3 陈述句不当标题题：无问号、≥18 词字、句读收尾的长句，且无强问词/任务引导词。
P4 结构标签与代码形态标题（问题解答/小结/题目描述、`<servlet>`、`size()`）不成题。
P5 “回答…为什么”框架语包裹的叙述句不是问句。
P6 无提问语义的编号陈述句留在父题答案（文档尚无任何题、试卷型文档、显式 Markdown
   编号标题除外；句中出现问词/任务词不算陈述句）。
P7 标题行无句读收尾 + 空行 + 下一行是 ≤10 字问句尾巴 → 合并判定（硬换行截断的标题问句）。
P8 题号带数量单位（“6.32位系统…”）按题号识别；题干去行尾全角页码。

chunk_v2(md_text) —— 切题器 v2 规范（2026-11-17 拍板，放宽判题信号 + 自检）
------------------------------------------------------------------
什么算一题（满足任一，不要求有题号）：
  1) 明确题号（v1 已有）；2) 问句：独立行以？结尾或含 什么是/如何/为什么/区别/谈谈/介绍/说说/有没有；
  3) 标题+讲解（v1 标题块）；4) 考点+答案："知识点：/考点：" 行。
什么不算：目录/代码块/表格/页眉页脚/水印/致谢·招聘广告（promo 行→leftovers why=致谢/广告）。
R2' 答案内部的列举编号与句中问词不判新题：只切"空行前置的独立问句行"；
     `区别：/如何实现：` 等冒号小节与归一化后不足 6 字的碎片留在父答案，不另起题。
输出：{"items":[{"seq","q","a","span","qtype","conf"}], "probe":[{"span","why"}],
       "coverage":float, "note":"扣除明细",
       "dedup_dropped":[{"span","q","why"}], "degenerate_spans":[{"span","q"}],
       "unrecognized_numbered":{"lines","chars"}}
  - qtype ∈ 八股|算法|项目|场景|HR（关键词启发式）
  - conf：high(题号/问句) / low(标题/考点) / none
  - dedup_dropped / degenerate_spans / unrecognized_numbered 是**诊断字段**（只计数、
    不改切题结果、不进 leftovers，避免扰动 coverage 扣除口径与门禁基线）：
    同题去重丢弃的 item、零长 span 不产题的 item、`_match_question` 命中却没成题的
    编号行（2026-12-06 三类缺陷定位后新增）。
  - coverage = (items 覆盖 − span 内噪声 − 疑似漏题) / (全长 − 可扣除)，
    扣除=目录/代码/表格/页码/引用/水印/致谢；疑似漏题=未成题的题号行
    （未识别正文含题号行，或跳号无问号被诊断的 dropped_qnos——从净覆盖扣回
    并在 note 报警，未成题也不得对自检不可见）
    （同一噪声不能既算覆盖又从分母扣，否则会 >1.0）
  - items 为空时 probe 必须非空（1–3 个候选区块）
render(md_text)：两步输出（第一步纯文本清单 ≤12 字/行，第二步 JSON）。

已知局限（诚实声明）
--------------------
- 空行后跳号且无问号的行按答案列表处理（并入当前题块），极端样本可能漏题；
  漏题内容仍在题块 a_text 内、源 span 可回溯，不会丢弃。
- 精度闸降级的内容去向不同：编号陈述句（P6）留在父题答案，仍可检索；陈述句标题、
  结构标签、框架问句（P3–P5）进 leftovers(why=未识别正文)，不再进入任何题块——
  这是有意的精度取舍，由 coverage 与 0 题文档数监控，极端样本（整篇是知识罗列的
  专题笔记）会 0 题。
- 无编号标题产出 qid=None 的"标题"块；正文型文档（如实操篇）会大量出现。
- 数字+小数（"1.5 倍"）用负向断言排除，但"1. 5 种"这类带空格的仍按题号对待。
"""
from __future__ import annotations

import bisect
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

CJK = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf]')

RE_NUM_DOT = re.compile(r'^\s*(?:#{1,6}\s+)?(\d{1,4})\s*[.、．]\s*(.+?)\s*$')           # 1. 2、 3．
RE_NUM_PAREN = re.compile(r'^\s*(?:#{1,6}\s+)?[（(](\d{1,4})[)）]\s*(.+?)\s*$')         # (1)
RE_NUM_TAIL = re.compile(r'^\s*(?:#{1,6}\s+)?(\d{1,4})\s*[)）]\s*(.+?)\s*$')           # 1) 1）
RE_DI = re.compile(r'^\s*(?:#{1,6}\s+)?第\s*(\d{1,4})\s*题[:：]?\s*(.*?)\s*$')          # 第N题
RE_HAN = re.compile(r'^\s*(?:#{1,6}\s+)?([一二三四五六七八九十]{1,3})\s*、\s*(.+?)\s*$')  # 一、
RE_HEADING = re.compile(r'^\s*(#{1,6})\s+(.+?)\s*$')
RE_DECIMAL = re.compile(r'^\s*(?:#\s*)?\d{1,4}\s*[.、．]\d')                             # 1.5 小数排除
RE_TOC = re.compile(r'[.．·•…]{3,}\s*\d{1,4}\s*$')
# 目录条目常被 PDF→md 转成整行加粗/强调（`**_12、xxx ........ 5_**`）：先剥掉行首尾
# 强调符再匹配 RE_TOC，否则行尾 `_**` 会让 `$` 锚点落空、整段目录裸奔成题。
RE_TOC_EM = re.compile(r'^[*_]+|[*_]+$')


def _strip_toc_emphasis(s: str) -> str:
    return RE_TOC_EM.sub('', s.strip())


def _is_toc_line(s: str) -> bool:
    return bool(RE_TOC.search(_strip_toc_emphasis(s)))
RE_PAGE = re.compile(r'^\s*(?:第\s*\d{1,4}\s*页(?:\s*[/共]\s*\d{1,4}\s*页)?|[-—–]\s*\d{1,4}\s*[-—–]?|\d{1,4}|=+\s*page\s*\d{1,4}\s*=+)\s*$', re.I)
RE_IMG = re.compile(r'!\[[^\]]*\]\([^)]+\)')
RE_GLUED = re.compile(r'(?:^|[\u4e00-\u9fff。？?!，,、；;：:\s])(\d{1,4})\s*[.、．]\s*(?=[^\d\s])')

# ---- v2 信号 ----
RE_INTERROGATIVE = re.compile(r'什么是|如何|为什么|区别|谈谈|介绍|说说|有没有|怎么办|怎么实现')
RE_QEND = re.compile(r'[?？]\s*$')
# 句中问号：问号后还跟着正文（两段式题干 / 题干后的括注）。
RE_INLINE_QMARK = re.compile(r'[\u4e00-\u9fffA-Za-z0-9）)」”]\s*[?？]\s*[\u4e00-\u9fffA-Za-z（(]')
RE_KPOINT = re.compile(r'^\s*(?:#{1,6}\s*)?(?:知识点|考点|面试点)[:：]\s*(.+?)\s*$')
# 推广行：强特征（链接/二维码/领取方式）直接剔除；弱词（招聘/广告/公众号…）只在不
# 像题目时才剔除，避免把「如何设计广告投放系统」「招聘系统怎么设计？」当广告。
RE_PROMO_STRONG = re.compile(r'https?://|www\.|二维码|加微信|扫码(?:关注|领取|进群|加)|免费领取|资料领取')
# 作者签名/文末三连页脚（2026-12-18）：可能跨行折行且首行常 >40 字，不受下方短行长度阈值限制。
RE_PROMO_SIGNATURE = re.compile(
    r'被编程耽误的文艺Tom|文艺\s*Tom|面试不再难|请动动手指|'
    r'关注我[，,]\s*面试')
RE_PROMO_WEAK = re.compile(r'公众号|关注我|感谢阅读|欢迎关注|加微信|联系方式|内推|简历投递|付费|星球|更多资源|招聘信息|招聘岗位|广告合作|推广合作')
# v2 增强（2026-11-17，解锁 432 件讲解型 md）：整行粗体剥壳 + 问题N 题号形态
RE_BOLD_LINE = re.compile(r'^\*\*(.+?)\*\*\s*:?\s*$')
RE_PROBLEM_N = re.compile(r'^\s*(?:#{1,6}\s+)?问题\s*([一二三四五六七八九十]{1,3}|\d{1,3})\s*[：:．.]?\s*(.*)$')
# `*` 分支负向前瞻：`**粗体行**` 不再被误判为列表项（曾挡住粗体问句信号）
RE_LIST_ITEM = re.compile(r'^\s*(?:[-+•]|(?!\*)\*|[>|\]]|#{1,6}\s|\d{1,4}\s*[.、．)）]|[（(]\d{1,4}[)）])')
# 12-19 复核跟进：面经清单的两种漏题形态（整篇题单门控命中才启用，见 _is_bullet_qlist_doc / _is_colon_qlist_doc）
RE_BULLET_LINE = re.compile(r'^\s*[-+•]\s+(\S.*?)\s*$')
RE_COLON_NUM = re.compile(r'^\s*(?:#{1,6}\s+)?(\d{1,3})\s*[:：]\s*(\S.*?)\s*$')
RE_ROUND_HEADER = re.compile(
    r'^(?:HR|hr|HR面|hr面|一面|二面|三面|四面|终面|总监面|交叉面|主管面|技术面|业务面|综合面|'
    r'电话面|视频面|现场面|笔试|初面|复面|leader面|Leader面|经理面|项目面|基础面|算法面)$')
RE_BULLET_NARRATIVE = re.compile(
    r'^(?:全程|记不太清|记不清|不太清楚|不太懂|基本上|以下应该|一面等|面LZ)')
RE_BULLET_SKILL = re.compile(
    r'^(?:熟悉|掌握|精通|了解|负责|参与|具备|熟练|善于|擅长|主要工作|工作经历|项目经历|教育背景|'
    r'个人评价|自我评价|技能清单)')
RE_QLIST_FIG = re.compile(r'^(?:配图\s*[（(]|!\[|[-_=*]{3,}\s*$)')

# docx 转文本没有 ``` 围栏时，代码会被当正文切成一题一行；这里做兜底识别。
RE_CJK = re.compile(r'[\u4e00-\u9fff]')
RE_CODE_HEAD = re.compile(r'^\s*(?:#\s*(?:include|define|ifdef|ifndef|endif|pragma)\b|//|/\s*\*)')
RE_CODE_CALL = re.compile(
    r'\b(?:printf|fprintf|malloc|calloc|realloc|free|strlen|strcpy|memcpy)\s*[（(]')
RE_CODE_ASSIGN = re.compile(r'^[A-Za-z_]\w*(?:\s*\[[^\]]*\])?\s*=\s*[^=]')

# ---- 文档结构识别（2026-11-20 切题回归修复）----
RE_TOC_HEADER = re.compile(r'^\s*(?:目\s*录|contents|table\s+of\s+contents)\s*$', re.I)
RE_MD_NUM_HEADING = re.compile(r'^\s*#{1,6}\s+\d{1,4}(?:\s*[.、．]|\s*[)）])')
RE_MD_H12 = re.compile(r'^\s*#{1,2}\s+\S')
RE_LIST_LEAD = re.compile(
    r'(?:如下|以下|下列|包括|包含|分为|分成|分别是|基本要素|几个方面|哪几种|哪些|几种|四种|三种'
    r'|步骤(?=\s*[：:])|建议(?=\s*[：:])|要点(?=\s*[：:]))')
# F5c：面经叙述行（“1、上来照例还是问了问项目：”）有题号但整行是
# 叙事，不是题；成题会偷走后面的叙述内容。
RE_NARRATIVE_LEAD = re.compile(r"(?:问了问|聊了聊|问了下|然后他就说|他就说|又问了|接着问)")
RE_NESTED_NUM = re.compile(
    r'^\s*(?:#{1,6}\s+)?((?:\d{1,3}\s*[.、．]\s*){2,})([^\d].+)$')
RE_HIER_NUM = re.compile(
    r'^\s*(?:#{1,6}\s+)?(\d{1,3}(?:\.\d{1,3}){2,3})\s+(.+)$')

# D3 大题说明行（「综合大题（五道选两道，每题 10 分）」）：考试说明不是题干。
RE_EXAM_SECTION = re.compile(
    r'(?:大题|综合题|选做题|简答题|论述题|编程题|问答题)'
    r'.{0,12}[（(][^）)]*(?:选|任选|每题|每道|共\s*\d+\s*分|\d+\s*分)[^）)]*[）)]')
# D3 强提问语义行首：答案列表状态不能吞掉这类编号子题。
RE_STRONG_QSTART = re.compile(
    r'^(?:什么是|什么|如何|怎么|为什么|为何|哪些|哪几|哪个|哪种|谈谈|说说|简述|简答|请解释|请描述|请说明|是否|能否)')

# ---- review2 移植（2026-11-20）：问句语义/章节/答案小节词汇 ----
# 提问动词只在行首生效，避免答案句中的问词把列表项误判成题。
RE_QUESTION_INTENT = re.compile(
    r'^(?:什么是|什么叫|如何|为什么|为何|谈谈|介绍|说说|说一下|有没有|怎么办|怎么样|怎样|怎么|'
    r'简述|解释|说明|描述|列举|列出|有哪些|哪一种|哪一个|哪些|是否|能否|请|给定|假设|已知|'
    r'实现一个|设计一个|设计|计算|求出|写一个|写出|手写|阐述|证明)')
# 弱问词需后接对象才是题：裸"区别/分析/判断"是答案小节标题，不误判为新题。
RE_WEAK_INTENT = re.compile(
    r'^(?:区别|比较|分析|判断|你知道|你了解)[\u4e00-\u9fffA-Za-z0-9(（]')
# 句尾疑问形态：`linux常用吗` / `用户研究分为哪两个方面` 没有行首问词也是题。
RE_QUESTION_SUFFIX = re.compile(
    r'(?:是什么|是什么原因|有什么区别|有什么作用|有哪些内容|会怎么样|怎么回事|是否正确|如何处理|如何解决|吗|'
    r'哪[一两二三四五六七八九十0-9]+(?:个(?:方面|问题|维度)?|种|方面|类|项)|哪几个|几种|几个|多少|'
    r'是(?:（|\()\s*\d+\s*个空\s*(?:）|\)))[?？。]?$')
# `呢` 是歧义语气词：只在句中带疑问代词时才判问句（"他还没来呢"是陈述句）。
RE_NE_QUESTION = re.compile(
    r'(?:为什么|为何|怎么|如何|怎样|什么|哪[些几个]|谁|是否|能否|多少)[^。！？!]{0,24}呢[?？。]?$')
# 答案小节引导词：这类编号标题留在父答案，不另起题。
RE_LIST_INTRO = re.compile(
    r'包括|分为|有如下|如下|分别|以下|特点|优点|缺点|组成|类型|阶段|步骤|'
    r'ACID|CAP|主要有|具体如下|可以分为|适用场合|适用范围|特征')
RE_SECTION_TITLE = re.compile(
    r'^(?:第\s*[一二三四五六七八九十0-9]+\s*[章节篇]|'
    r'[一二三四五六七八九十]+[、.．]\s*)?.{1,48}'
    r'(?:面试题|基础篇|进阶篇|提高篇|专题|章节|目录|总结|汇总|概述|知识点汇总|题库)'
    r'\s*[:：。．]?$')
# 段落标题的"意图闸"：词尾命中上面那串词、但句子里有明显提问/比较语义时，
# 它是真题不是章节（"为什么要使用 Executor 线程池框架"曾被一刀切成章节，2026-11-24）。
# 词表只加"面试题汇总"这一项——实测再加 基础/篇/框架/经验 会让 20 篇回归语料的
# 弱题（章节标题/碎句被当题）从 477 涨到 490，属于用 P0 换 P0（见 docs/52 §3）。
RE_TITLE_INTENT = re.compile(
    r'(?:为什么|为何|如何|怎样|怎么|什么|哪些|哪个|哪一种|是否|能否|多少|区别|对比|用过|吗)')
SECTION_TITLE_MAXLEN = 24      # 章节标题都是短标签；长句即使以"框架/经验"结尾也不是标题


def _is_section_title(text: str) -> bool:
    """章节标题判定：词尾模式 + 长度 + 无提问语义（三关都过才算）。

    只靠词尾模式会把真题误杀——实测生产库里 33 条以"框架/编程/提高"结尾的题干
    （如"为什么要使用Executor 线程池框架"）会被判成章节并截断答案。
    """
    s = unicodedata.normalize("NFKC", (text or "").strip())
    if not s or len(s) > SECTION_TITLE_MAXLEN:
        return False
    if "？" in s or "?" in s or RE_TITLE_INTENT.search(s):
        return False
    return bool(RE_SECTION_TITLE.match(s))


def _strip_all_numbering(text: str) -> str:
    """去掉行首一层或多层题号/列表号，用于代码判定（不改动题干）。

    #83：用偏移推进代替每层整串切片——嵌套编号极深时不再 O(k·L) 复制。
    """
    s = strip_bold((text or "").strip())
    pos = 0
    pat = re.compile(r'(?:#{1,6}\s+)?(?:\d{1,3}|[一二三四五六七八九十]{1,3})\s*[.、．)）]\s*')
    while True:
        m = pat.match(s, pos)
        if not m:
            break
        pos = m.end()
        while pos < len(s) and s[pos].isspace():
            pos += 1
    return s[pos:]


def _is_codeish(text: str) -> bool:
    """行级代码判定：优先代码标点/关键字，放过“int 类型占几个字节”这类自然语言题。"""
    s = _strip_all_numbering(text)
    if not s:
        return False
    # 行尾空括号是选择题题干占位（带中文内容）；`int main （）` 这类无中文代码行不在此列。
    if re.search(r'[（(]\s*[)）]\s*$', s) and CJK.search(s):
        return False
    # 右括号+问号收尾是题干续段（`class）？`），不是代码。
    if re.search(r'[？?]\s*$', s) and re.search(r'[）)]', s):
        return False
    if s in ("{", "}", "};", "});", ");"):
        return True
    if RE_CODE_HEAD.match(s) or RE_CODE_CALL.search(s):
        return True
    if re.match(r'^\s*(?:if|for|while|switch|catch|return|else)\b', s, re.I):
        return True
    if re.match(r'^\s*而\s*[（(]', s):          # OCR 把 while 译成“而”
        return True
    if re.match(r'^\s*(?:const|static|unsigned|signed|struct|class|enum|typedef)\b', s, re.I):
        return True
    if re.match(r'^\s*(?:int|char|float|double|long|short|void|bool|size_t)\b', s, re.I):
        # 只有带代码标点/符号的声明才判代码；纯中文题干如“int 类型占几个字节”保留。
        return bool(re.search(r'[;=,\[\](){}*（）]', s)) or not RE_CJK.search(s)
    if re.match(r'^\s*(?:&&|\|\|)', s):
        return True
    if re.match(r'^\s*\((?:\s*(?:int|char|float|double|long|short|void|bool|size_t|unsigned|signed)\b)', s, re.I) and not RE_CJK.search(s):
        return True
    if re.match(r'^\s*\[[^\]]+\]\s*[?？;]?\s*$', s) and not RE_CJK.search(s):
        return True
    if re.search(r'=', s) and not _looks_questionish(s):
        return True
    if re.search(r'[\[\]]', s) and re.search(r'[（）()]', s) and not _looks_questionish(s):
        return True
    return bool(re.search(r'(?:;|\+\+|--|->|==|!=|<=|>=|\+=|-=)', s)) and not _looks_questionish(s)


def _toc_density(lines: List[str], j: int, window: int = 12) -> float:
    """j 之后 12 个非空行中“大纲形态”行的占比（F1 目录前瞻）。

    大纲形态 = 点线/页码，或短行（≤60）且不以句末标点（。！）收尾。
    问号结尾算大纲：目录条目本来就是问句（“Java 语⾔有哪些特点?”）。
    正文答案段落多带句号，密度会掉下来，以此区分目录条目与正文标题。
    """
    seen = got = 0
    for k in range(j + 1, min(len(lines), j + 400)):
        x = lines[k].strip()
        if not x:
            continue
        seen += 1
        if (_is_toc_line(x) or RE_PAGE.match(x)
                or (len(x) <= 60 and not re.search(r"[。！]$", x))):
            got += 1
        if seen >= window:
            break
    return (got / seen) if seen else 0.0


def _toc_mask(lines: List[str]) -> set[int]:
    """识别文首目录区，返回需要标为 toc 的行号集合。

    目录经常跨行、跨页，不能只靠“点线+页码”的单行正则。这里以“目录”标题为
    起点，以第一个非目录的 H1/H2 标题（或连续页码后的首个正文行）为终点。
    """
    n = len(lines)
    start = None
    for i in range(min(n, 240)):
        # NFKC：PDF 文字层常把「目录」输出为兼容字符 ⽬录（U+2F6C）。
        if RE_TOC_HEADER.match(unicodedata.normalize("NFKC", lines[i].strip())):
            start = i
            break
    if start is None:
        return set()
    leaders = pages = outline = 0
    saw_entry = False
    end = n
    ended_at_heading = False
    # F7：预计算 H1/H2 行号索引，两处“后 5000 行内是否有 H12”的窗口扫描
    # 从 O(n·5000) 降为 O(log n)；行为与逐行 any() 完全一致。
    h12_idx = [i for i, x in enumerate(lines) if RE_MD_H12.match(x.strip())]

    def _future_h12(j: int) -> bool:
        pos = bisect.bisect_left(h12_idx, j)
        return pos < len(h12_idx) and h12_idx[pos] < j + 5000

    for j in range(start + 1, n):
        s = lines[j].strip()
        if not s:
            continue
        if RE_PAGE.match(s):
            pages += 1
            saw_entry = True
            continue
        if _is_toc_line(s):
            leaders += 1
            saw_entry = True
            continue
        if re.fullmatch(r'[-=_—–\s]{3,}', s):
            continue
        # 目录条目多为 #### / 缩进 / 带页码；H1-H2 且不带点线，视为正文开始。
        # 无点线/页码的目录（兼容字符 ⽬录）靠短大纲条目累积证据，
        # 但必须真的遇到正文 Markdown 标题才截断，避免把全文当目录。
        # F1（金标 S0496）：目录自带 "## N." 条目时，首个 H12 可能仍是目录行
        # （075 目录 ~900 行，旧逻辑在第一条 "## 1." 就截断，其余条目裸奔成题）。
        # 前瞻 12 个非空行：多数仍是大纲形态则视为目录延续，否则才是正文标题。
        if RE_MD_H12.match(s) and not _is_toc_line(s) and (leaders >= 2 or outline >= 3):
            if _toc_density(lines, j) >= 0.6:
                outline += 1
                saw_entry = True
                continue
            end = j
            ended_at_heading = True
            break
        if not RE_MD_H12.match(s) and len(s) <= 60 and not re.search(r'[。！？!?]$', s):
            outline += 1
        # 有目录条目、但后面没有 H1/H2 时，遇到第一个真正题目行就结束，
        # 避免把正文全部当作目录。
        if (saw_entry and not _is_toc_line(s)
                and (_match_question(s) or _is_qline(s))
                and not _future_h12(j)):
            end = j
            break
        # 无 Markdown 标题的 PDF 目录：连续页码后，首个不缩进、非目录样式行视为正文。
        # 但若后面 5000 行内还有 H1/H2，优先等真正的正文标题，避免目录页脚提前截断。
        if (pages >= 3 and not _future_h12(j) and not s.startswith((" ", "\t"))
                and not _is_toc_line(s) and len(CJK.findall(s)) >= 4):
            end = j
            break
    if not saw_entry and not (ended_at_heading and outline >= 3):
        # 只有“目录”标题、后面没有点线/页码/大纲条目证据：不能把全文当目录。
        return {start}
    return set(range(start, end))


def _local_outline_mask(lines: List[str], blocked: set[int]) -> set[int]:
    """后文重复出现、且首现后无答案正文的层级题目首现 → 局部目录（review2）。

    PDF 转 Markdown 常在章节开头插入局部大纲（无“目录”字样、无页码）。
    只对层级/双层编号（4.1.13 / 42.3.）启用；要求同一规范化题干在后文再次出现，
    且首现到下一道题之间没有实质答案正文，避免误删真正的无答案问题。

    三层“目录/大纲”掩码分工（同一文档三者判定口径不同，缺一会有幽灵题）：
      - _toc_mask：文首“目录”区，靠点线/页码/短大纲条目 + H12 前瞻密度；
      - _local_outline_mask（本函数）：正文中部、无“目录”字样的局部大纲，
        靠层级题号“首现 + 后文重复 + 中间无答案”；
      - answer_label / answer_subpoint_restart：答案区内重启的小节标签
        （“## 1. 共同点”“知识点/详解”），靠 qid<=last_qid 且无问句语义。
    075 实测：三者须各自覆盖；仅靠任一层都会漏（如行 273 的 H12 大纲项
    两层都不盖，行 851 的 5.2.x 条目只有本层盖住）。
    """
    # 评审 T90：`_match_question` 是一串正则，本函数原先对**同一行**最多判 4 遍
    # （首段号码行、run 段的 hier_idx 全量、key 段前扫、run 段 repro）。行文本在一趟里
    # 不会变，所以按行号缓存一次，整个函数只判一遍；判据与逐次调用完全等价。
    #
    # 顺带记一条反例，避免以后又被"看起来更优的写法"绕回去：把首现排序后改成
    # "一个只前进的游标走到底"实测没有收益（密集形态甚至更慢），因为真正的成本是
    # `_match_question` 的次数，不是循环步数——把次数降到 1 才是有效优化。
    _q_cache: Dict[int, Optional[Tuple[Optional[int], str, str]]] = {}

    def _q_at(i: int) -> Optional[Tuple[Optional[int], str, str]]:
        if i not in _q_cache:        # 值为 None 也是合法结果，不能用 .get 判空
            _q_cache[i] = _match_question(lines[i])
        return _q_cache[i]

    occurrences: Dict[str, List[int]] = {}
    for i, line in enumerate(lines):
        if i in blocked or not line.strip():
            continue
        if not (RE_NESTED_NUM.match(line) or RE_HIER_NUM.match(line)):
            continue
        q = _q_at(i)
        if not q or not q[1].strip():
            continue
        key = _QNORM_CLEAN.sub("", q[1].lower())
        if len(key) < 6:
            continue
        occurrences.setdefault(key, []).append(i)
    out: set[int] = set()
    for indices in occurrences.values():
        if len(indices) < 2:
            continue
        for idx in indices[:-1]:
            next_q = idx + 1
            while next_q < len(lines) and not _q_at(next_q):
                next_q += 1
            if next_q >= len(lines):
                continue
            intervening = [x.strip() for x in lines[idx + 1:next_q] if x.strip()]
            has_answer = any(
                _qnorm_len(x) >= 18
                and not _is_section_title(x)
                for x in intervening)
            if not has_answer:
                out.add(idx)

    # ---- P2-2：正文缺失/编号粘连的章内目录 run ----
    # key 后文再现≥2 对「编号粘连」「正文缺失」两类失效，改用区间信号：
    # 连续层级编号行之间没有实质答案正文（排除问句/粘连标题/章节标题）即为目录 run。
    def _run_answer_len(idx_list: List[int]) -> int:
        total = 0
        for k in idx_list:
            x = lines[k].strip()
            if _is_section_title(x):
                continue
            if _q_at(k):                 # T90：同一批行已在上面判过，复用缓存
                continue
            if _is_qline(x) or _is_question_heading(x):
                continue
            total += _qnorm_len(x)
        return total

    RUN_MIN, ANS_BREAK, REPRO_RATIO = 8, 50, 0.5
    hier_idx = [
        i for i, line in enumerate(lines)
        if i not in blocked and line.strip()
        and (RE_NESTED_NUM.match(line) or RE_HIER_NUM.match(line))
        and _q_at(i)
    ]
    i = 0
    while i < len(hier_idx):
        run = [hier_idx[i]]
        j = i + 1
        while j < len(hier_idx):
            intervening = [
                k for k in range(run[-1] + 1, hier_idx[j])
                if lines[k].strip()
            ]
            if _run_answer_len(intervening) >= ANS_BREAK:
                break
            run.append(hier_idx[j])
            j += 1
        if len(run) >= RUN_MIN:
            # 只有「正文缺失/编号粘连」的目录 run 才整体标 toc：
            # 正常目录（key 后文精确再现）交给上面的 key 再现逻辑，避免 span 归并。
            repro = 0
            for idx in run:
                qq = _q_at(idx)
                if qq and qq[1].strip():
                    key = _QNORM_CLEAN.sub("", qq[1].lower())
                    if key in occurrences and len(occurrences[key]) >= 2:
                        repro += 1
            if repro / len(run) < REPRO_RATIO:
                for k in range(run[0], run[-1] + 1):
                    if lines[k].strip() and k not in blocked:
                        out.add(k)
        i = j
    return out


def _match_nested_number(line: str) -> Optional[Tuple[int, str]]:
    """`1. 2. 题干` / `42.3. 题干` / `11.3.1 题干` → (最后一层题号, 题干)。"""
    m = RE_NESTED_NUM.match(line)
    if m:
        nums = re.findall(r'\d{1,3}', m.group(1))
        if nums:
            return int(nums[-1]), m.group(2).strip()
    m = RE_HIER_NUM.match(line)
    if m:
        nums = re.findall(r'\d{1,3}', m.group(1))
        if nums:
            return int(nums[-1]), m.group(2).strip()
    return None


def _is_list_item_question(qtext: str) -> bool:
    """编号列表项是否带独立提问语义；不带则默认是答案列表。"""
    s = strip_bold((qtext or "").strip())
    if not s:
        return False
    if len(s) > 160:
        return True
    if s.rstrip().endswith(("：", ":")):
        return True
    if re.search(r'[?？]', s) or _is_qline(s):
        return True
    if _is_question_heading(s):
        return True
    if re.match(r'^(?:如何|怎么|为什么|什么|哪些|哪几|哪个|哪种|是否|能否|请|谈谈|说说|介绍|解释)', s):
        return True
    if re.match(r'^通过.{0,20}(?:生成|填充|输出|计算|求|实现)', s):
        return True
    return False


def _looks_section_line(s: str) -> bool:
    """面经里的“阿里二面/总监面/HR面/基础篇”等无编号章节标题。"""
    if not s or len(s) > 40 or re.search(r'[?？]', s):
        return False
    # 完整句子（带句读）是正文，不是章节标题；否则“面试官都喜欢这么问”会重置题号。
    if re.search(r'[。，；!！]', s):
        return False
    if RE_LIST_ITEM.match(s) or RE_KPOINT.match(s):
        return False
    return bool(re.search(
        r'(?:面经|面试|一面|二面|三面|四面|HR面|总监面|交叉面|基础篇|进阶篇|总结篇|'
        r'数据结构篇|算法篇|第[一二三四五六七八九十0-9]+[章部分节])', s))



def is_code_fragment(q: str) -> bool:
    """判断一行是否代码/代码碎片（只拦短行，带问句特征的不拦）。"""
    s = (q or "").strip()
    if not s or len(s) > 160:
        return False
    if re.search(r'[?？]', s) or RE_INTERROGATIVE.search(s[:12]):
        return False
    if RE_CODE_HEAD.match(s):
        return True
    if re.match(r'^\s*(?:if|for|while|switch|return)\s*\(', s):
        return True
    if RE_CODE_CALL.search(s):
        return True
    if RE_CODE_ASSIGN.match(s):
        return True
    if re.match(r'^[A-Za-z_][\w\s\*]*\([^)]*\)\s*$', s) and not RE_CJK.search(s):
        return True
    if re.search(r'[;{}]\s*$', s) and s.count(';') >= 1:
        return True
    if re.search(r'(?:\+\+|->)', s) and not re.search(r'[，。；：]', s):
        return True
    return False


def strip_bold(s: str) -> str:
    """整行粗体剥壳：`**xxx**` → xxx（含尾冒号容差）；非整行粗体返回原文。"""
    m = RE_BOLD_LINE.match(s)
    return m.group(1).strip() if m else s


def _is_standalone_question_intent(text: str) -> bool:
    """独立问句补充：直接数量问法，或条件场景后接完整问句。"""
    s = unicodedata.normalize("NFKC", strip_bold(str(text or "").strip()))
    if not s or len(s) > 200 or s.endswith("。"):
        return False
    if (re.match(r'^(?:如果|最后|首先|其次|再次|然后|接着|当前|目前|这时|此时|因此|所以|'
                 r'例如|比如|其中|通常|一般|作用|原理|实现方式|特点|优点|缺点|步骤|总结|注意|说明)', s)
            or re.search(r'表示|也就是说|换言之|举例来说', s)):
        return False
    if (not re.search(r'[，,；;]', s)
            and re.search(
                r'(?:最多|最少|至少|至多|一共|总共|共)[^。！？!]{0,40}'
                r'(?:多少(?:个|种|类|项|次|遍|轮|字节|位|条)|哪[一二三四五六七八九十0-9]+个(?:方面|问题|维度))',
                s)):
        return True
    return bool(re.match(r'^在[^。！？!]{0,80}[，,]当[^。！？!]{0,100}时[，,]', s)
                and re.search(r'如何|怎么|为什么|为何|哪个|哪种', s)
                and not re.search(r'表示|说明|例如|比如|必须|需要|规定|相当于|首先|然后', s))


def _has_question_intent(text: str) -> bool:
    """题干/任务语义：问词在行首或句尾疑问形态；英文类型名续段（class）？）不算。"""
    s = unicodedata.normalize("NFKC", strip_bold(str(text or "").strip()))
    s = re.sub(r"^[^A-Za-z0-9\u3400-\u9fff]+", "", s).strip()
    if not s:
        return False
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:[)）])?[?？]", s):
        return False
    task_signal = bool(
        re.match(r'^(?:检查|阅读|分析)(?:以下|下面)?(?:代码|程序)', s)
        or re.match(r'^考虑(?:以下|下面).{0,40}(?:代码|程序)', s)
        or re.match(r'^通过.{0,20}(?:生成|填充|输出|计算|求|实现)', s))
    codeish = _is_codeish(s)
    fill_blank_signal = bool(
        len(s) <= 240 and re.search(r'_{2,}', s)
        and (not codeish or re.search(
            r'寻找|计算|求出|多少|哪[一二三四五六七八九十0-9]+个|是否|如何|次数|个数|复杂度|概率|结果|输出|创建|反射|数为',
            s)))
    if codeish:
        return bool(RE_QEND.search(s) or RE_QUESTION_INTENT.search(s)
                    or re.match(r'^猜(?:数字|单词|数字游戏)', s)
                    or task_signal or fill_blank_signal)
    if (RE_QEND.search(s) or RE_QUESTION_INTENT.search(s) or RE_QUESTION_SUFFIX.search(s)
            or RE_WEAK_INTENT.search(s) or RE_NE_QUESTION.search(s)):
        return True
    if task_signal or fill_blank_signal:
        return True
    # 句中问号（“作用是什么？若一个类没有声明构造方法…”“…实现原理？（高频问题）”）
    # 与句尾问号同义：编号行即使没有空行前置也是新题，否则整行被并入上一题答案。
    # “单点故障？不存在的！…”是感叹不是提问（_is_rhetorical_qmark）。
    if (RE_INLINE_QMARK.search(s) and not RE_TOC_DOTS.search(s)
            and not _is_rhetorical_qmark(s)):
        return True
    if (len(s) <= 160 and not s.endswith("。")
            and not re.search(r'[，,；;]', s)
            and re.search(r'如何|怎么|为什么|为何|哪个|哪种', s)
            and not re.match(r'^(?:作用|原理|实现方式|特点|优点|缺点|步骤|总结|注意|说明)[：:]', s)):
        return True
    if (len(s) <= 200 and not s.endswith("。")
            and re.search(
                r'(?:那么|则|请问|问)[^。！？!]{0,100}'
                r'(?:多少(?:个|种|类|项|次|遍|轮|字节|位|条)|哪[一二三四五六七八九十0-9]+个(?:方面|问题|维度))',
                s)
            and not re.match(r'^(?:当前|目前|这时|此时|因此|所以|例如|比如|其中|通常|一般)', s)):
        return True
    # 选择题空括号占位 + 题干引导词：没有问号也是题。
    if (re.search(r"[（(]\s*[）)]$", s)
            and re.match(r"^(?:以下|下列|哪(?:一|个|些|项)|哪个|哪些|何者|若|假设|已知|给定)", s)):
        return True
    return bool(re.match(r"^你(?:知道|了解|熟悉).{0,16}(?:哪些|什么|多少|如何|怎么)", s))


def _cjk_len(s: str) -> int:
    """汉字数 + 英文词数：英文类名/关键字不能把短题干撑成“长句”。"""
    cjk = len(CJK.findall(s))
    return cjk + len(re.findall(r"[A-Za-z_][A-Za-z_0-9.]*", s))


def _is_statement_like(s: str) -> bool:
    """陈述句形态（行内无问号时才有意义）：带句读的长句，或以句号/分号收尾的长句。

    题干是短语或问句；解释性正文才是“逗号 ≥1 且 ≥18 词字”或“句号收尾且 ≥18 词字”
    的句子。短题干不受影响：“阐述静态变量和实例变量的区别。”“Redis 的两种持久化方式。”
    """
    s = strip_bold((s or "").strip())
    if re.search(r"[?？]", s):
        return False
    return _cjk_len(s) >= 18 and (bool(re.search(r"[\u4e00-\u9fff][，,]", s))
                                  or bool(re.search(r"[。；;！!]\s*$", s)))


def _is_weak_evidence_sentence(s: str) -> bool:
    """句读长句，且提问证据薄弱：只有名词型问词散落句中，或 ≥3 个逗号的长句。"""
    if not _is_statement_like(s):
        return False
    # 疑问代词（是什么/如何/为什么/有哪些…）在句中也是提问证据：题干常是
    # “话题 + 逗号 + 为什么…”（“142 为什么引入偏向锁、轻量级锁，介绍下升级流程”）。
    # 只有名词型问词（原理/作用/区别/机制…）散落在句读长句里，或 ≥3 个逗号的
    # 长句，才按陈述句处理。
    if RE_TASK_DIRECTIVE.match(s):
        return False
    if RE_STRONG_QWORD.search(s) and not (
            re.search(r"[。；;！!]\s*$", s)
            and len(re.findall(r"[\u4e00-\u9fff][，,]", s)) >= 3):
        return False
    return True


# 题干任务引导词：“简单描述 A、B 的区别，对数据…”带再多句读也是题。
RE_TASK_DIRECTIVE = re.compile(
    r"^(?:请问|请|简单描述|简要描述|简单介绍|简要介绍|简述|描述|阐述|说明一下|说明|谈谈|说说|"
    r"介绍下|介绍一下|介绍|解释下|解释一下|解释|讲讲|讲一下|聊聊)")


RE_STRONG_QWORD = re.compile(
    r"是什么|什么是|如何|怎么|为什么|为何|哪些|哪几|哪个|哪种|有什么|有何|什么时候|何时|是否|能否|可否|吗")

RE_LEAD_NOISE = re.compile(
    r"^(?:(?:Q|问|题目|问题)\s*[：:]|\d{1,3}\s*[.、．)）\]]"
    r"|那么|那|请问|试问|但是|但|并且|且|还|也|又|则|比如说|比如|而"
    r"|[\s“\"「『‘'(（\[\*_>·•\-]+)+")
RE_INTER8 = re.compile(RE_INTERROGATIVE.pattern)
RE_FRAME_HEAD = re.compile(r"^(?:#|//|/\*)|^(?:回答|解释|说明|理解|讨论|知道|清楚|明白|分析|判断|考虑|思考|搞懂|弄清|了解)")


def _is_framed_question(s: str) -> bool:
    """问词不在行首、而是被“回答/解释/讨论…为什么”这类框架语包裹 → 不是在提问。

    行首的引号、`Q:`/`问：` 标签、题号、括号、语气词（那/那么/请问）都算行首
    （`[4. 如何规避…]`、`“为什么…”`、`那如何避免单点呢？`）；带问号的行一律不算。
    """
    if re.search(r"[?？]", s):
        return False
    t = RE_LEAD_NOISE.sub("", s)
    m = RE_INTER8.search(t[:8])
    if not m or m.start() == 0:
        return False
    head = t[:m.start()]
    if not RE_FRAME_HEAD.match(head):
        return False
    return _cjk_len(s) >= 14 and bool(re.search(r"[，,。；;]", s))


def _qmark_head(s: str, m: "re.Match") -> str:
    """RE_INLINE_QMARK 的匹配从问号前一个字符起：这里取问号之前的整段文本。"""
    return s[:m.start() + re.search(r"[?？]", m.group(0)).start()]


def _is_rhetorical_qmark(s: str) -> bool:
    """句中问号前没有提问实体（“单点故障？不存在的！”）：感叹/反问语气，不是在出题。

    句尾问号（“懂了吗？”）不在此列；问号前 ≥5 个词字（“线程池原理？各个参数的作用。”）
    或带疑问代词的也不算。
    """
    m = RE_INLINE_QMARK.search(s)
    if not m or RE_QEND.search(s):
        return False
    # “SpringMVC 流程？答：…”是问答同行：问号后紧跟答案引导，问号前就是题干。
    qpos = m.start() + re.search(r"[?？]", m.group(0)).start()
    if RE_ANSWER_LEAD.match(s[qpos + 1:].lstrip()):
        return False
    head = _qmark_head(s, m)
    return _cjk_len(head) < 5 and not RE_STRONG_QWORD.search(head)


def _heading_probe(lines: List[str], i: int, qtext: str) -> str:
    """标题行被硬换行截断、问句尾巴落在下一行时，用“本行 + 下一行”判定标题语义。

    `#### 29.1 面试官：那么，前面有提到三级缓存，三级缓存的作用` + 空行 + `是什么？`：
    只看本行是带句读的陈述句，接上下一行才是题。本行已有句读收尾的不探。
    """
    if RE_WRAP_TERMINAL.search(qtext):
        return qtext
    j = i + 1
    while j < len(lines) and not lines[j].strip():
        j += 1
    if j >= len(lines):
        return qtext
    nxt = strip_bold(lines[j].strip())
    # 只认“尾巴碎片”（是什么？/而不是红黑树？）；独立成句的问句（“什么是缓存穿透？”）
    # 是下一题，不能探进来——否则 `#### 缓存穿透` 这类标签标题会被探针抬成空答案题。
    if (len(nxt) <= 10 and not nxt.startswith(("#", "|", ">", "![", "```"))
            and not RE_LIST_ITEM.match(nxt) and not RE_ANSWER_LEAD.match(nxt)
            and not RE_STRONG_QSTART.match(nxt) and not RE_QUESTION_INTENT.match(nxt)
            and (_is_qline(nxt) or _has_question_intent(nxt))):
        return qtext + nxt
    return qtext


def _is_qline(s: str) -> bool:
    """v2 问句行判定：以？结尾，或问词出现在行首 8 字内（防"做详细介绍"类行中误命中）。
    整行粗体先剥壳（`**说说 Spring AOP**` → `说说 Spring AOP`）。"""
    s = strip_bold(s.strip())
    # 换行后的 `class）？` / `String) ?` 是上一题英文类型名的尾段，不是独立英文题。
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:[)）])?[?？]", unicodedata.normalize("NFKC", s)):
        return False
    if RE_QEND.search(s):
        return True
    # 选择题常以空括号收尾：`瀑布模型开发流程（）`
    # 但 `start()` / `run()` 这类方法调用结尾是答案正文，不是选择题空括号。
    if (re.search(r'[（(]\s*[)）]\s*$', s)
            and not re.search(r'[A-Za-z_][A-Za-z0-9_]*\s*\(\s*\)\s*$',
                              unicodedata.normalize("NFKC", s))):
        return True
    # 结论/过渡/说明句里的问词不是题干。
    if re.match(r'^(?:这就是|所以|因此|也就是说|综上|总之|那么|可见|于是|'
                r'至于|先解释|首先|其次|再次|然后|最后|先说|再说|接着|需要|'
                r'答[：:]|回答[：:]|解析[：:]|解答[：:])', s):
        return False
    if re.match(r'^(?:的|了|是|在|和|与|及|并|而|但|就|也|都|其|此|该)\s', s):
        return False
    if (len(s) <= 180 and re.search(r'_{2,}', s)
            and re.search(r'(?:寻找|计算|求出|多少|哪[一二三四五六七八九十0-9]+个|是否|如何|次数|个数|复杂度)', s)):
        return True
    # `Redis 是内存数据库` 是陈述句；`ReadWriteLock 是什么` 仍是问句。
    if re.match(r'^[A-Za-z][A-Za-z0-9_\s]*是(?!什么|否)', s):
        return False
    if _is_framed_question(s):
        # 叙述句常以句号收尾（“…第二个就是，不同方法的优劣是什么。”）：句尾的名词型问词
        # 是转述，不是提问；题干不会以句号收尾。
        return (bool(RE_QUESTION_SUFFIX.search(s) or RE_NE_QUESTION.search(s))
                and not s.rstrip().endswith("。"))
    return (RE_INTERROGATIVE.search(s[:8]) is not None
            or RE_QUESTION_SUFFIX.search(s) is not None
            or RE_NE_QUESTION.search(s) is not None)


def _is_strong_qline(s: str) -> bool:
    """强问句信号：行首强问词（RE_STRONG_QSTART）+ 问号收尾（RE_QEND）。

    P1 去掉 prev_blank 硬依赖后，用它替代过宽的 _is_qline 作为"无需空行前置
    即可独立成题"的判定。比 _is_qline 严格（是其子集）：答案正文里的设问句
    （"这个功能常用吗？"行首"这个"非强问词）不会被误拆，而"什么是最左前缀
    原则？"这类行首问词+问号收尾的真题能接住（金标 E_ANSWER_BLEED 漏切）。
    """
    s = strip_bold(s.strip())
    return bool(RE_QEND.search(s) and RE_STRONG_QSTART.match(s))


def _is_wrapped_tail(inner: str) -> bool:
    """硬换行残句：句号出现在疑问词之前，说明行首是上一句的尾巴，不是独立问句。

    PDF 转出的 md 每行都是独立段落，prev_blank 恒为真，不拦就会把答案正文提成题
    （实测全量 43 条，全是残句）。问号收尾的行不拦：`5。为什么主方法必须是静态的？`
    是 `N。` 编号真题。
    """
    m = RE_INTERROGATIVE.search(inner[:8])
    return bool(m and "。" in inner[:m.start()] and not RE_QEND.search(inner))


RE_EXPLANATION_TAIL = re.compile(r'(?:下图便是|如下图所示|我建议|我们来看|具体实现如下)')


def _strip_explanation_tail(s: str) -> str:
    """任务型题干（无问号）后粘连的说明句截断，只切说明连接词、不碰问号。

    PDF 常把节标题与首句粘在同一行（金标 S0537 型“说⼀下Java对象的创建
    过程下图便是 Java 对象的创建过程…”）。题号行的 qtext 可能是多行题干
    的首行（D1 回接前），故此处不能做问号截断，否则误伤续行题干。
    """
    s = s.strip()
    if "?" not in s and "？" not in s:
        cut = RE_EXPLANATION_TAIL.search(s)
        if cut and cut.start() >= 4:
            return s[:cut.start()].rstrip()
    return s


def _trim_question_text(s: str) -> Tuple[str, str]:
    """拆「问句 + 尾部」：返回 (题干, 被摘下并应并入答案的尾巴)。

    三种尾巴分开处理（报告第 4 条）：
    - `答案：/答：/解析：` 开头 → 切下，放回答案首行（原本就丢在中间）；
    - 仍是问句（`…？B 是什么？`）→ 留在题干，两条问句都不能丢；
    - 正文解释（`…？对比面向过程，是两种不同的角度…`）→ 切下并入答案，
      否则题干会被一整段解释撑长（实测 541e8a8a 这类文档）。
    旧实现在首个问号处一律截断，第二种情况的两个问句文本直接消失。
    """
    s = s.strip()
    m = re.match(r"^(.{1,120}?[?？])\s*(.{4,})$", s)
    if m:
        head, tail = m.group(1).strip(), m.group(2).strip()
        if re.match(r"^(?:参考答案|答案|解析|答)\s*[：:]", tail):
            return head, tail
        # 尾巴里还夹着后续题号（PDF 抽出的整段没有换行，`…嘛？我回答。8、手撕算法…`）：
        # 切了会把后面的题吞进答案，整行留给后续编号切分。
        if re.search(r"\d{1,4}\s*[.、．)）]\s*\S", tail):
            return s, ""
        if tail.endswith(("?", "？")):
            return s, ""
        # 短尾巴才算第二问句；长尾巴即使含「区别/什么」也是正文解释
        # （实测有 90 字的线程池段落被 _is_qline 误判成问句灌进题干）。
        if len(tail) <= 40 and _is_qline(tail):
            return s, ""
        # 没有句末标点的短尾巴多半是折行后的题干续行（“接口是否可继承…？抽象类是否可实现”
        # 下一行才是“（implements）接口？”），切了会把题干拆断。但 PDF 抽出的正文常常整段
        # 没句号，长尾巴仍按正文切走（“< 106”这类页码残渣也在这里切走）。
        if not tail.endswith(("。", "！", "!")):
            if len(tail) <= 20 and (CJK.search(tail) or re.match(r"^[（(\[A-Za-z]", tail)):
                return s, ""
            return head, tail
        return head, tail
    return _strip_explanation_tail(s), ""


# D1 题干续行回接（docs/37 line_wrap_split）：题干以连接词/介词悬空结尾，
# 下一内容行是问句形态的短行 → 续回题干，不另成题、不并入答案。
RE_STEM_DANGLING = re.compile(r'[的和与或及中对把被将在是为而但则之其该等地得所并跟向从到过着了，、:：]$')
RE_ANSWER_LEAD = re.compile(r'^(?:答案|答[：:]|解[：:]|解析|参考|示例|代码|注意|说明|综上|总之)')


def _is_stem_continuation(prev_q: str, line: str) -> bool:
    """line 是否为悬空题干 prev_q 的换行续段（保守）。

    问句形态短行 + 非问句形态续段（数学式/中文半句被换行、空行拆断）都认；
    答案引导、题号、代码、章节标题、列表项开路时不认，防止把真实答案误并回题干。
    """
    s = strip_bold((line or "").strip())
    if not s or len(s) > 60 or not prev_q:
        return False
    if (RE_LIST_ITEM.match(s) or RE_DECIMAL.match(s) or RE_ANSWER_LEAD.match(s)
            or _match_question(line) is not None
            or _is_codeish(s) or _is_promo(s) or _looks_section_line(s)):
        return False
    prev_done = bool(re.search(r'[。！？?!]$', prev_q.rstrip()))
    # P1-3(b)：题干未封口时，续段以虚词开头（「…多进制」+「的计算机，为什么」）
    # 是上一句被换行拆开的强信号；独立问句/答案句几乎不以虚词开头。
    if (not prev_done
            and re.match(r'^(?:的|了|是|在|和|与|及|并|而|但|就|也|都|其|此|该)(?=\S)', s)):
        return True
    if _is_qline(s) or _is_question_heading(s):
        # 原判据：prev 以连接词/介词悬空结尾。
        if RE_STEM_DANGLING.search(prev_q.rstrip()):
            return True
        # P1-1 兜底：prev 以实词（动词等）结尾时，紧随的极短问句行仍是题干续行
        # （S0129 "…最后结束" + "的线程?"）。用 ≤15 字 + 问号收尾双条件收窄，
        # 避免把答案里的短问句误并回题干。
        if (len(s) <= 15 and re.search(r'[?？]\s*$', s)
                and not RE_QUESTION_INTENT.match(s)):
            return True
        return False
    # P1-3(a)/(c)：非问句形态续段（金标 E_STEM_SPLIT：数学式、中文半句换行）。
    if prev_done:
        return False
    # (a) 题干以「证明/求/计算」等任务词+冒号收尾 → 其后命题/公式是题干。
    if (prev_q.rstrip().endswith(('：', ':')) and not re.search(r'_{2,}', prev_q)
            and re.search(r'(?:证明|求证|求|计算|求解|写出|推导|化简|等于|结果|输出)', prev_q)):
        return True
    # (c) 题干以助词/连接词悬空 + 续段极短（半个词/短片段）。
    return bool(RE_STEM_DANGLING.search(prev_q.rstrip())) and len(s) <= 15


def _join_stem(a: str, b: str) -> str:
    if a and b and a[-1].isascii() and a[-1].isalnum() and b[0].isascii() and b[0].isalnum():
        return a + " " + b
    return a + b


def _looks_questionish(s: str) -> bool:
    """推广过滤用：像题目/问句的行不按广告剔除（不要求空行等块级条件）。"""
    s = strip_bold(s.strip())
    return bool(RE_QEND.search(s) or RE_INTERROGATIVE.search(s[:8]) or RE_KPOINT.match(s))


def _is_question_heading(s: str) -> bool:
    """章节/加粗小标题是否具备题目语义。

    `_is_qline` 只查行首 8 字，像“sleep方法和wait方法有什么区别”这种
    问词在句中的标题会漏；这里补一层“标题型问句”判定，但仍排除
    “知识点汇总/本地方法栈/简化配置”这类答案小节。
    """
    s = strip_bold((s or "").strip())
    if not s:
        return False
    # 列表/对比引导句先排除：“两者的主要区别如下：”虽含问词，但不是题目。
    if s.endswith(("：", ":")) and re.search(r'(?:如下|以下|包括|几点|几个方面)', s):
        return False
    if re.match(r'^(?:两者|二者|下面|下列|主要|具体来看|简单来说|也就是说|需要注意)', s):
        return False
    # 答案里的枚举/说明句，不是标题：“首先说清楚什么是缓存”。
    if re.match(r'^(?:首先|其次|再次|然后|最后|先说|再说|接着|至于|先解释)', s):
        return False
    if re.match(r'^(?:的|了|是|在|和|与|及|并|而|但|就|也|都|其|此|该)\s', s):
        return False
    if re.match(r'^[A-Za-z][A-Za-z0-9_\s]*是(?!什么|否)', s):
        return False
    if _is_qline(s) or RE_KPOINT.match(s):
        return True
    # 编号标题里问号在句中（`接口是否可继承（extends）接口？抽象类是否可实现`）也是题。
    # “单点故障？不存在的！…”：问号前没有提问实体，是感叹语气，不是标题问句。
    if _is_rhetorical_qmark(s):
        return False
    if re.search(r'[?？]', s) and len(s) <= 160:
        return True
    if len(s) > 60:
        return False
    if re.match(r'^(?:简单总结|总结一下|简单来说|也就是说|需要注意)', s):
        return False
    # 陈述句闸：行里没有问号、却是带句读的长句（“…这种方式虽然没有客户端发现的缺点，
    # 但是它的缺点是保证Router的高可用。”），句中的 原理/作用/如何 只是叙述用词，不是题。
    if _is_weak_evidence_sentence(s):
        return False
    if s.endswith("。") and not re.search(r'[?？]', s):
        return (len(s) <= 35 and bool(re.search(
            r'(?:如何|怎么|为什么|为何|是什么|什么是|哪些|哪几|哪个|哪种|区别|流程|机制|作用|原理|实现方式)',
            s)))
    return bool(re.search(
        r'(?:是什么|什么是|如何|怎么|为什么|为什么|为何|哪些|哪几|哪个|哪种|区别|作用|原理|流程|'
        r'机制|优缺点|优点|缺点|使用场景|实现方式)', s))


def _heading_questionish(qtext: str) -> bool:
    """F5（金标 S0517/S0533）：Markdown 编号标题成题的最低语义门槛。

    编号标题（`## N. xxx`）没有统一问句形态：真题干可能是问句、任务句
    或短名词短语（030 型 `## 11. Oracle JDK 和 OpenJDK 的对⽐`）；但
    “熟悉/了解/掌握”开头的技能罗列、“…为了让⼤家更清楚…”这类节头+
    说明句也是编号标题，被当题会带来答案 bleed。成题至少要有：问句/
    任务语义，或不含句读的短名词短语。
    """
    s = unicodedata.normalize("NFKC", qtext or "").strip()
    if not s:
        return False
    # 文档骨架标签（“问题解答”“4 小结”“题目描述”）与代码形态标题（“</servlet>”“min()”）
    # 会被下面的短名词短语闸放进题池；它们是结构，不是题。
    if _is_structural_label(s):
        return False
    # 技能罗列列表项（“熟悉如何优化 Java 代码…”）是简历/学习建议，不是题。
    if re.match(r"^(?:熟悉|了解|掌握|精通|具备)", s) and not s.rstrip().endswith(("?", "？")):
        return False
    if (RE_QEND.search(s) or _has_question_intent(s)
            or RE_QUESTION_SUFFIX.search(s) or _is_question_heading(s)):
        return True
    # 短名词短语标题（“Oracle JDK 和 OpenJDK 的对⽐”）按题处理；过短的
    # （“队列”，qnorm<3）是答案小节，带句读/说明句形态的（“招聘⼈数 ：秋招
    # 多于春招 ；”）不是题。
    return _qnorm_len(s) >= 3 and len(s) <= 40 and not re.search(r"[，,；;。.！!]", s)


_QNORM_CLEAN = re.compile(r"[^\u4e00-\u9fa5a-z0-9]+")
# 结构/流程标签与代码形态标题：成题语义为空。
RE_STRUCT_LABEL = re.compile(
    r"^(?:问题解答|问题分析|问题拆解|解题思路|思路分析|题目描述|题目分析|复杂度分析|小结|总结|概述|"
    r"简介|前言|面试准备|工作感悟|参考答案|题解|解题|目录|致谢|参考资料|扩展阅读|版权声明|"
    r"原文链接|答案解析|答案|解析|示例代码|代码示例|代码|示例|备注|学习说明)[：:]?$")
RE_STRUCT_NUM_PREFIX = re.compile(r"^[\d.、．\s]+")


def _is_structural_label(s: str) -> bool:
    s = RE_STRUCT_NUM_PREFIX.sub("", strip_bold(s or "").strip())
    if s.startswith("<"):
        return True
    if re.fullmatch(r"[A-Za-z_][\w.*<>]*\([^()\u4e00-\u9fff]*\)", s):
        return True
    return bool(RE_STRUCT_LABEL.match(s))


# 面经叙事标记：叙述句里出现，试卷/题库的题干里基本不出现（有提问语义的行已先排除）。
RE_NARRATIVE_BODY = re.compile(
    r"面试官|自我介绍|然后|接着|完了|之后|先是|上来|问我|问了|聊了|聊了聊|HR|hr|打电话|接电话|"
    r"开始提问|群面|单面|二面|一面|三面|终面|笔试完|面试完|面试的时候|面试时")


# 句中任务/出题引导词：不在行首也算题干（“最后我来问你…，如何用天平最快…”
# “（机器学习理论）请描述 K-means 的原理…”“一道算法题: 给三个数 N,S,T…”）。
RE_TASK_MID = re.compile(
    r"(?:^|[，,。：:；;\s）)】])(?:请问|请|简述|简要描述|简要介绍|简单介绍|描述|阐述|说明|谈谈|说说|"
    r"介绍|解释|讲讲|讲一下|讲下|聊聊|列举|列出|写出|写一个|实现一个|设计一个|计算|求出|求|任举|"
    r"举例|有没有|还有没有|给你|给定|已知|假设|假如|若|要求|给|"
    r"实现(?!了|的|过|原|类|机|方式)|解决|找出|填写|写代码|开发[一⼀]?个)"
    r"|进行(?:排序|反转|交换|合并|遍历|去重)")


def _is_declarative_item(qtext: str) -> bool:
    """无提问语义的编号陈述句（“3. PriorityBlockingQueue：支持优先级排序的无界阻塞队列。”）。

    面经/笔记里的编号多为叙述、步骤、知识罗列；题库里的编号题干要么带问句/任务语义，
    要么是不带句读的短短语（“Redis 的两种持久化方式。”）。句号/分号收尾的句子、
    多逗号的长句、带面经叙事标记的逗号句按答案列表处理，留在父题答案里。
    单逗号的无语义短句不拦：试卷题干常是这个形态（“排名前 4 个国内视频网站，国外最好的
    视频网站”）。选择题/填空（空括号、下划线）与题型前缀（“场景题：”）不算陈述句。
    """
    s = strip_bold((qtext or "").strip())
    if len(s) < 10 or re.search(r"[?？]", s) or s.rstrip().endswith(("：", ":")):
        return False
    if (_has_question_intent(s) or _is_question_heading(s)
            or re.search(r"[（(]\s*[）)]|_{2,}", s)
            or re.match(r"^(?:场景题|算法题|笔试题|手写题|编程题|设计题|项目题|追问|问答题|简答题"
                        r"|选择题|填空题|判断题|论述题|计算题|案例分析)", s)):
        return False
    if RE_STRONG_QWORD.search(s) or RE_TASK_MID.search(s):
        return False
    if re.search(r"[。；;！!]\s*$", s):
        return _cjk_len(s) >= 12
    commas = len(re.findall(r"[，,]", s))
    return _cjk_len(s) >= 14 and (commas >= 2 or (commas == 1 and bool(RE_NARRATIVE_BODY.search(s))))


RE_DEC_UNIT = re.compile(
    r'^\s*(?:#{1,6}\s+)?(\d{1,3})\s*[.、．](\d{2,}(?=[位个年人倍万亿条张种次台端口届期]))(.*)$')
RE_BLANK_OR_OPTION = re.compile(r'[（(]\s*[）)]|_{3,}|^\s*(?:#\s*)?[A-D][、.．]\s*\S')
# 编程题题库的题面结构：题干（常为陈述句）+ 示例/输入描述/输出描述。命中说明本文档的
# 编号陈述句是题而不是答案列表（`峰值元素是指其值大于左右相邻的元素。`）。
RE_CODING_HEAD = re.compile(
    r'^(?:#{1,6}\s*)?(?:[一二三四五六七八九十\d]+\s*[.、．]?\s*)?'
    r'(?:编程题|上机题|机试题|算法题|题目描述|编程实现)\s*[：:]?$')
RE_CODING_SAMPLE = re.compile(
    r'^(?:示例|样例)\s*(?:[一二三四五六七八九十\d]+)\s*(?:[：:]|[）)]|$)|'
    r'^(?:输入描述|输出描述|输入格式|输出格式|数据范围|输入样例|输出样例)\s*[：:]?$')
RE_CODING_TITLE = re.compile(r'LeetCode|剑指\s*Offer|算法面试题库|算法面试题|编程题库|上机笔试|在线编程|编程题')
# 混合标题（“Java 编程题与八股总结”）不是编程题题库：整篇关掉编号陈述句闸会把
# 八股正文里的编号列表全降级。同一行同时命中两者时不算。
RE_NONCODING_TITLE = re.compile(r'八股')


def _is_coding_doc(lines: List[str]) -> bool:
    """编程题题库：编程题型标题 + 编号示例 / 输入输出描述。

    `示例：java -Xmx3550m …` 这类命令示例、`示例一：在 Users 表中…` 这类讲解
    不算——只认“示例+编号”“输入/输出描述”与编程题型标题，避免误关其他文档的
    编号陈述句闸。
    """
    norm = [unicodedata.normalize("NFKC", ln.strip()) for ln in lines]
    if any(RE_CODING_TITLE.search(ln) and not RE_NONCODING_TITLE.search(ln)
           for ln in norm[:6]):
        return True
    heads = sum(1 for ln in norm if RE_CODING_HEAD.match(ln))
    samples = sum(1 for ln in norm if RE_CODING_SAMPLE.match(ln))
    return (heads >= 1 and samples >= 1) or heads >= 2 or samples >= 3
RE_TOC_DOTS = re.compile(r"(?:\.{4,}|…{2,}|·{4,})")
# 只认全角页码：生产链路先 NFKC（１１０→110），全角页尾不可达；而放宽到半角会
# 误伤「…一个逻辑记录长度为80」这类题干末尾数值（抽样 2595 条命中 0 例真目录、2 例真数值），
# 故 T39 不实施，只保留全角规则与行为测试。
RE_TOC_PAGE_TAIL = re.compile(r'(?<=[\u4e00-\u9fff])[０-９]{2,4}\s*$')


def _qnorm_len(s: str) -> int:
    """与 question_freq.normalize 同口径的可见文本长度，用于挡住会被 extract 丢弃的碎片。"""
    return len(_QNORM_CLEAN.sub("", s.lower()))


def _is_promo(s: str) -> bool:
    """致谢/招聘/推广短行判定：强特征直接命中；弱词只在不像题目时命中。"""
    if RE_PROMO_SIGNATURE.search(s) and not _looks_questionish(s):
        return True
    if len(s) > 40:
        return False
    if RE_PROMO_STRONG.search(s):
        return True
    return bool(RE_PROMO_WEAK.search(s)) and not _looks_questionish(s)

_HAN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8,
        "九": 9, "十": 10, "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15,
        "十六": 16, "十七": 17, "十八": 18, "十九": 19, "二十": 20}
for _t in "二三四五六七八九":
    _HAN[f"{_t}十"] = int("一二三四五六七八九".index(_t) + 1) * 10
    for _u in "一二三四五六七八九":
        _HAN[f"{_t}十{_u}"] = int("一二三四五六七八九".index(_t) + 1) * 10 + \
            int("一二三四五六七八九".index(_u) + 1)

MAX_TOKENS = 1200


def _tokens(text: str) -> int:
    cjk = len(CJK.findall(text))
    return cjk + (len(text) - cjk) // 4


# 判断题答案词表（2026-12-05）：答案列整列都是「正确/错误」「是/否」时，短行重复会被
# 水印规则（≤12 字、≥3 次）整批吞掉，判断题全变空答案。这些词按答案处理，不判水印。
JUDGE_ANSWERS = frozenset({
    "正确", "错误", "对", "错", "是", "否", "√", "×", "✓", "✗",
    "true", "false", "yes", "no", "t", "f", "正确。", "错误。",
})


def _looks_like_answer_head(line: str) -> bool:
    """题干后第一个非空行是否"更像答案"而不是版式噪声（2026-12-05）。

    只认两类：判断题答案词（正确/错误/对/错/是/否…）、纯数字（数值答案）。
    这两类一旦被水印/页码规则吞掉，题就变成空答案且 coverage 仍报 1.0。
    实测 20 篇固定语料里「题干后首行」的水印命中 237 处，绝大多数是
    `普通人`/`高手`/`面试点评` 这类版式标签，不能一刀切放过，故只放这两类。

    纯数字这条是有意"宁放不吞"的：页码（`RE_PAGE` 也匹配裸数字）与数值答案在
    这一行上不可区分，吞掉的代价是整题空答案且 coverage 仍报 1.0，而误放一个
    页码只是答案前缀多一行。评审 L2 提议"page 行不放行"，与
    `tests/test_answer_head_drop.py::test_numeric_answers_survive_page_rule`
    的直接要求冲突，故**不改代码**，口径记在 docs/64 §3.3 L2。
    """
    s = (line or "").strip()
    if not s:
        return False
    if s.lower() in JUDGE_ANSWERS:
        return True
    return bool(re.fullmatch(r"\d{1,4}", s))


def _is_answer_prose(line: str) -> bool:
    """这一行是不是"答案正文"（区别于编号行、短标签、分隔线、章节行）。"""
    s = (line or "").strip()
    if not s:
        return False
    if set(s) <= set("-=*_~# "):                  # 分隔线
        return False
    if _match_question(line) is not None:
        return False
    if RE_ANSWER_LEAD.match(s):                   # "答案要点："/"答：" 是答案引导
        return True
    if len(s) <= 8 and not re.search(r"[。！？；，,.;!?]", s):
        return False                              # "JVM"/"开源框架"/"Java 基础"是标签
    if _looks_section_line(s):
        return False
    return True


_NO_ANSWER_LOOKBACK = 400


def _no_answer_body_between(lines, lo: int, hi: int) -> bool:
    """(lo, hi) 之间是否没有任何答案正文。回扫窗口有上限，避免长文档 O(n²)。"""
    for j in range(max(lo + 1, hi - _NO_ANSWER_LOOKBACK), hi):
        if _is_answer_prose(lines[j]):
            return False
    return True


def _is_question_list_doc(lines) -> bool:
    """整篇是不是"题单"：编号行密集、以自然语言题干为主、且几乎都不带答案正文。

    腾讯篇/华为篇/京东篇这类大厂真题题单整篇只有编号问句、没有答案；带答案的文档
    （题 + 答案要点）比例会远高于 0.2，不进这个模式，行为完全不变。自然语言占比
    条件用来挡 OCR 代码文档——那里的编号行是代码行，不是题干。
    """
    numbered = []
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        m = _match_question(ln)
        if m is not None:
            numbered.append((i, (m[1] or "").strip(), m[0]))
    if len(numbered) < 5:
        return False
    natural = [i for i, stem, _ in numbered if len(stem) >= 4 and not _is_codeish(stem)]
    if len(natural) < 5 or len(natural) / len(numbered) < 0.5:
        return False                              # OCR 代码文档：编号行是代码不是题干
    # 题单的题号单调递增；答案要点会在题号上重启（"1. 题" → "1. 要点" → "2. 要点"），
    # 这类编号行不是题单成员，重启比例高就说明整篇是"题 + 编号答案要点"。
    qids = [q for _, _, q in numbered if q is not None]
    pairs = len(qids) - 1
    if pairs >= 4:
        restarts = sum(1 for a, b in zip(qids, qids[1:]) if b <= a)
        if restarts / pairs > 0.2:
            return False
    with_ans = 0
    for k, (i, _, _) in enumerate(numbered):
        nxt = numbered[k + 1][0] if k + 1 < len(numbered) else len(lines)
        if any(_is_answer_prose(lines[j]) for j in range(i + 1, nxt)):
            with_ans += 1
    return with_ans / len(numbered) <= 0.2


def _is_narrative_bullet(s: str) -> bool:
    """面经清单里的叙述性自述条目（“全程自己讲了很多”“记不太清楚了…”）不是题。"""
    if RE_BULLET_NARRATIVE.match(s):
        return True
    qcue = r'[?？]|什么|如何|怎么|为什么|哪些|哪几|区别|实现|原理|作用|介绍|讲讲|讲一下|说一下|谈谈|说说'
    if re.search(r'我|自己|LZ|lz|楼主|本人', s) and not re.search(qcue, s):
        return True
    if re.match(r'^(?:面试官|楼主|没有.{0,12}(?:背景|竞赛))', s) and not re.search(qcue, s):
        return True
    return False


def _is_round_header(s: str) -> bool:
    return bool(RE_ROUND_HEADER.match(s))


# 题单模式下，缩进比题级 bullet 深 ≥ 该值的 `-` 行视为该题的嵌套子列表（答案要点），不是新题。
QLIST_SUB_INDENT = 2


def _bullet_indent(ln: str) -> int:
    """bullet 行的缩进宽度（tab 按 4 个空格算）。"""
    s = ln.expandtabs(4)
    return len(s) - len(s.lstrip(" "))


def _qlist_para_gap(lines: List[str]) -> int:
    """题单文档的段落边界空行阈值：取最常见的行间空行数；若正文每行之间本来就有
    2 个空行（PDF 转文本常见），则把阈值抬到主导间距 +1，避免把正常折行拆开。"""
    gaps: List[int] = []
    blanks = 0
    first = True
    for ln in lines:
        if ln.strip():
            if not first:
                gaps.append(blanks)
            first = False
            blanks = 0
        else:
            blanks += 1
    if not gaps:
        return 2
    dominant = Counter(gaps).most_common(1)[0][0]
    return 2 if dominant <= 1 else dominant + 1


def _is_qlist_fig_or_rule(s: str) -> bool:
    return bool(RE_QLIST_FIG.match(s))


def _is_bullet_qlist_doc(lines: List[str]) -> bool:
    """整篇是否为「面经纪要式纯题单」：轮次标题（一面/二面/HR/总监面…）下全是 `- ` 列表题，
    列表行占非空行 40%+、列表 ≥6 条，且没有别的编号题。

    只在这种明确结构下才把 `- ` 列表项当题（12-19 复核：全库仅命中 5 篇 0 题的面经清单）；
    普通文档里的 `- ` 答案要点/技能罗列不受影响。
    """
    bullets = [m.group(1).strip() for ln in lines for m in [RE_BULLET_LINE.match(ln)] if m]
    nonempty = [ln.strip() for ln in lines if ln.strip()]
    if len(bullets) < 6 or not nonempty or len(bullets) / len(nonempty) < 0.4:
        return False
    sections = sum(1 for s in nonempty if _is_round_header(s) or _looks_section_line(s))
    if sections < 2:
        return False
    return sum(1 for ln in lines if _match_question(ln) is not None) <= 2


def _is_colon_qlist_doc(lines: List[str]) -> bool:
    """整篇是否为 `1：题干 / 2：题干` 冒号编号题单（NFKC 后为 `1:`）：编号从 1 连续、至少 2 题、
    过半带提问语义，且没有别的编号题（12-19 复核：全库仅命中样本 11 的 docx/pdf 两篇）。"""
    items = []
    for ln in lines:
        m = RE_COLON_NUM.match(ln)
        if m:
            body = m.group(2).strip()
            if len(body) >= 4 and RE_CJK.search(body):
                items.append((int(m.group(1)), body))
    if len(items) < 2:
        return False
    qids = [q for q, _ in items]
    if qids[0] != 1 or any(b != a + 1 for a, b in zip(qids, qids[1:])):
        return False
    if sum(1 for ln in lines if _match_question(ln) is not None) > 2:
        return False
    qlike = sum(
        1 for _, b in items
        if (_has_question_intent(b) or _is_question_heading(b) or _is_qline(b)
            or RE_STRONG_QWORD.search(b) or re.search(r'区别|作用|原理|什么是', b)
            or re.match(r'^(?:请问|请|谈谈|说说|介绍|解释|为什么|如何|怎么)', b)))
    return qlike / len(items) >= 0.5


def _is_qlist_line(stem: str) -> bool:
    """题单里的编号行：代码行（"5. char * convert_path_opt（const char * path）"）不是题。"""
    if _is_codeish(stem) and not _has_question_intent(stem):
        return False
    if RE_INLINE_HIER.search(stem):
        return False                              # 行内层级题号归 S4 预拆分
    return True


_HIER_GLUE = re.compile(r'\d{1,4}(?:\.\d{1,3}){2,}[ 	]+')


def _hier_glued_bodies(stem: str) -> List[str]:
    """层级题干里粘连后续层级题号时拆成多题。

    S4 预拆分（`_split_inline_hierarchical_lines`）用 `RE_INLINE_HIER`，其前置断言要求编号
    前不是汉字，所以"说说 volatile 的作用4.1.6 说说 synchronized"这种紧贴粘连漏网。

    L5（2026-12-11）：版本号（`JDK 1.8.0 里…`）也是三段数字，按题号拆会把题干削碎
    （`JDK` 3 字随后又被调用方的 `len >= 4` 滤掉，直接丢）。命中版本语境的位置不作拆分点。
    """
    marks = [m for m in _HIER_GLUE.finditer(stem) if not _is_version_number(stem, m.start())]
    if not marks:
        return [stem]
    # 只剥"每段自己开头的层级题号"。原来对所有段一律 `_HIER_GLUE.sub(count=1)`，
    # 会连首段正文里的版本号一起抹掉（`JDK 1.8.0 里…` → `JDK 里…`）：版本号已被
    # 剔出 `marks`，但 `sub` 是重新扫文本的，照样命中。
    segments = []
    seg = 0
    for m in marks:
        segments.append(stem[seg : m.start()].strip())
        seg = m.start()
    segments.append(stem[seg:].strip())
    out: List[str] = []
    for k, text in enumerate(segments):
        if not text:
            continue
        if k:                                    # 首段之前没有题号，不做任何剥离
            head = _HIER_GLUE.match(text)
            if head:
                text = text[head.end() :].strip()
        if text:
            out.append(text)
    return out


def _glued_parts(qid, qtext):
    """R9 粘连拆分：行内出现 n==qid+1 的编号时原地拆成多题。"""
    parts, cur_qid, seg_start = [], qid, 0
    for m in RE_GLUED.finditer(qtext):
        num = int(m.group(1))
        if num == cur_qid + 1:
            parts.append((cur_qid, qtext[seg_start:m.start(1)].rstrip()))
            cur_qid, seg_start = num, m.start(1)
    parts.append((cur_qid, qtext[seg_start:].rstrip()))
    return parts


def _match_question(line: str) -> Optional[Tuple[Optional[int], str, str]]:
    """返回 (qid|None, q_text, style)；style ∈ {题号, 标题}。"""
    line = strip_bold(line)          # 整行粗体题号（**1. 什么是 X**）先剥壳再匹配
    # 网页/PDF 标题常把“参考：URL”和下一节层级编号拼在一行：
    # `参考：https://... 11.3.0 如何查看...` / `...图11.1.7 什么是 mongod？`
    # 先去掉 URL，再取行内层级编号之后的题干，避免引用和编号进入题干。
    line = re.sub(r'https?://\S+', ' ', line)
    marker = re.fullmatch(r'\s*(?:#{1,6}\s+)?(\d{1,3})\s*[.、．]\s*', line)
    if marker:
        return int(marker.group(1)), "", "题号"
    # 行内出现“11.1.7 什么是…”这类层级编号：取最后一个编号后的题干。
    # 典型来源是网页/PDF 把“参考：URL”或上一节标题和下一节题目拼在同一行。
    for hm in reversed(list(re.finditer(r'\d{1,3}(?:\.\d{1,3}){2,3}', line))):
        if hm.start() <= 0:
            continue
        if _is_version_number(line, hm.start()):
            continue          # L5：`JDK 1.8.0` 是版本号，不能把题干前半句当"引用残渣"丢掉
        body = line[hm.end():].strip()
        if (len(body) >= 4 and not _is_codeish(body)
                and not body.startswith(("的", "了", "是", "在", "和", "与"))
                and (_is_question_heading(body)
                     or re.match(r'^(?:什么|如何|怎么|为什么|为何|哪些|哪几|哪个|哪种|请|简述|说说|介绍|解释|描述|实现|编写|设计|给定|求)', body))):
            return None, body, "标题"
    nested = _match_nested_number(line)
    if nested and (re.search(r'[?？]', nested[1]) or len(nested[1]) >= 4):
        return nested[0], nested[1], "题号"
    # L3（2026-12-11）：两级层级子题（`3.1 用过哪些数据类型？…`）。RE_NESTED_NUM 只认
    # ≥3 段，两级形态落到下面的 RE_DECIMAL 被当小数吞掉——`## 3、Redis` 后的
    # `3.1…3.6` 于是整节并进父题答案（生产实测：十几个真问题只切出 1 题）。
    # 收口取最保守的三条同时成立：点后 1~3 位 + 点后紧跟空白（`3.14`/`3.5万` 都不算）
    # + 正文带问号收尾或标题语义。
    # 评审 T49（H1，2026-12-14）收窄：小数 + 量词/单位（`1.5 倍扩容的原理`）是数量不是题号——
    # 原实现会返回题号 1、题干只剩「倍扩容的原理」（丢前缀 + 凭空造题）。命中 `_DECIMAL_UNIT_HEAD`
    # 即交回下面的 RE_DEC_UNIT / RE_DECIMAL，恢复 L3 之前的"小数不成题"。同时删掉
    # `not _is_version_number(line, hm2.start(2))`：它在本分支永远为 False（`hm2` 要求数字在行首，
    # 数字前只可能是空白/`#`/上一段数字，而 `_VERSION_CTX` 要求版本关键字紧贴数字），留着只会误导。
    hm2 = re.match(r'^\s*(?:#{1,6}\s+)?(\d{1,3})\.(\d{1,3})\s+(\S.*)$', line)
    if hm2:
        body = hm2.group(3).strip()
        # 粘连行（`3.4 分页机制…! 面试官：分页和分段…？`）交给下面的面试官剥离分支，
        # 否则真问题会带着"面试官："前缀成题。
        glued_iv = re.search(r'(?:⾯试官|面试官|追问|继续问|接着问)\s*[：:]', body)
        if (len(body) >= 4 and not _is_codeish(body) and not glued_iv
                and not _DECIMAL_UNIT_HEAD.match(body)
                and (re.search(r'[?？]\s*$', body) or _is_question_heading(body))):
            return int(hm2.group(1)), body, "题号"
    # `6.32位系统上有什么细微差别？`：6. 后接两位以上数字 + 量词，是题号而不是小数
    # （版本号/倍数的各位数不会是“32位”“10个”），不能被 RE_DECIMAL 吞掉。
    dm = RE_DEC_UNIT.match(line)
    if dm:
        return int(dm.group(1)), (dm.group(2) + dm.group(3)).strip(), "题号"
    if RE_DECIMAL.match(line):
        return None
    # 中文逗号题号：`54，jsp静态包含和动态包含的区别`
    m = re.match(r'^\s*(\d{1,3})\s*[，,]\s*(.+)$', line)
    if m:
        body = m.group(2).strip()
        if re.search(r'[?？]', body) or _is_question_heading(body):
            return int(m.group(1)), body, "题号"
    for pat in (RE_NUM_DOT, RE_NUM_PAREN, RE_NUM_TAIL):
        m = pat.match(line)
        if m:
            return int(m.group(1)), m.group(2), "题号"
    m = RE_DI.match(line)
    if m:
        return int(m.group(1)), m.group(2), "题号"
    m = RE_PROBLEM_N.match(line.strip())      # 问题N 形态（面向字节/连环炮系列主流题号）
    if m:
        body = m.group(2).strip()
        if body:                              # 问题一：正文 → 题号块
            qid = int(m.group(1)) if m.group(1).isdigit() else _HAN.get(m.group(1), 0)
            return qid, body, "题号"
        return None                           # 纯标记行：由调用方 last_problem_mark 武装下一行
    m = RE_HAN.match(line)
    if m and m.group(1) in _HAN:
        return _HAN[m.group(1)], m.group(2), "题号"
    m = RE_HEADING.match(line)
    if m:
        return None, m.group(2), "标题"
    return None


RE_INLINE_HIER = re.compile(r'(?<![\w./])(\d{1,4}(?:[.、．]\d{1,3}){2,})[ \t]+')
RE_INLINE_QNO = re.compile(r'(?<![\w./()])(\d{1,3})\s*[.、．]\s*(?=[^\d\s]|$)')
# L5（2026-12-11）：三段数字前面紧贴版本语境（`JDK1.8.0` / `JDK 1.8.0` / `版本 1.2.3`）时
# 是版本号，不是层级题号。实测语料 1274 个行内层级匹配里有 10 个是版本号
# （`MySQL 8.0.13 版本…`、`Spring 5.1.3 @RestController`），按题号拆会把题干/答案切成碎片。
_VERSION_CTX = re.compile(
    r'(?<![A-Za-z0-9])(?:JDK|jdk|Java|java|JAVA|Spring|spring|SpringBoot|springboot|Python|python'
    r'|Node|node|Vue|vue|React|react|MySQL|mysql|Redis|redis|Tomcat|tomcat|Nginx|nginx'
    r'|版本|ver|Ver|VER|v|V)[\s\-_]*$')


def _is_version_number(text: str, start: int) -> bool:
    """`text[start:]` 起头的三段数字是不是版本号（L5）。"""
    return bool(_VERSION_CTX.search(text[max(0, start - 12):start]))


# 评审 T49（H1，2026-12-14）：L3 两级层级题号的"小数 + 量词"排除表。
# `N.M` 后面紧跟量词/单位时，`N.M` 是数量而不是题号（`1.5 倍扩容的原理` / `1.5 万级并发…`）。
# 单位表刻意只收"几乎不会作为题干首词"的量词；个/位/条/种/次/期/元/秒/线程/端口 这类既能计量
# 又能起词的字不收，否则会误伤 L3 修回来的真题（`3.1 线程安全怎么保证？`、`3.1 秒杀怎么设计？`）。
# 残留（有意不改）：`3.14 什么是圆周率？` 这类"小数 + 疑问词"仍按 L3 当题号——属本轮收窄范围之外。
_DECIMAL_UNIT_HEAD = re.compile(r'^(?:倍|万|亿|千|百|兆|毫秒|分钟|小时|公里|米|克|斤|吨|折)')
# #83：单行行内题号候选上限——超过即整行不做行内拆分（病态密度行按整行处理，
# 避免每个匹配 O(L) 前后缀切片的二次方复制；正常文档一行不会有上百个题号）。
INLINE_MATCH_CAP = 64


def _inline_questionish(text: str) -> bool:
    s = strip_bold((text or "").strip())
    if len(s) < 4:
        return False
    if re.match(r'^(?:作用|原理|实现方式|特点|优点|缺点|步骤|总结|注意|说明)[：:]', s):
        return False
    codeish = _is_codeish(s)
    exam_signal = bool(
        len(s) <= 240 and re.search(r'_{2,}', s)
        and (not codeish or re.search(
            r'寻找|计算|求出|多少|哪[一二三四五六七八九十0-9]+个|是否|如何|次数|个数|复杂度|概率|结果|输出|创建|反射|数为',
            s)))
    if codeish:
        return bool(RE_QEND.search(s) or _has_question_intent(s) or exam_signal)
    return bool(_has_question_intent(s) or _is_question_heading(s) or exam_signal)


def _split_inline_hierarchical_lines(md_text: str) -> Tuple[List[str], List[int]]:
    """把正文行内粘连的层级题号或普通题号拆成虚拟行，保留原文字符偏移。

    `使用命令 ... 11.3.1 什么是复制？` 中命令属于前一答案，`11.3.1` 才是新题起点。
    普通题号只在答案选项/闭标点之后且后缀有题目语义时拆分，避免误切答案列举。
    """
    source_lines = md_text.splitlines(keepends=True)
    lines: List[str] = []
    starts: List[int] = [0]
    pos = 0
    for raw_idx, raw in enumerate(source_lines):
        split_points: List[int] = []
        plain = raw.strip()
        if plain and not plain.startswith(("#", "```", "~~~", ">")):
            matches = sorted(list(RE_INLINE_HIER.finditer(plain))
                             + list(RE_INLINE_QNO.finditer(plain)), key=lambda m: m.start())
            if len(matches) > INLINE_MATCH_CAP:
                matches = []      # #83：病态密度行不拆，整行按原语义处理
            for m in matches:
                suffix = plain[m.end():].strip()
                prefix = plain[:m.start()].strip()
                if not prefix:
                    continue
                if m.re is RE_INLINE_HIER:
                    if _is_version_number(plain, m.start()):     # L5：`JDK 1.8.0` 不是题号
                        continue
                    if (len(suffix) >= 4 and not _is_codeish(suffix)
                            and not suffix.startswith(("的", "了", "是", "在", "和", "与"))
                            and (prefix[-1] in "）)】」』。！？!?；;：:"
                                 or _is_question_heading(suffix)
                                 or re.match(r'^(?:什么|如何|怎么|为什么|为何|哪些|哪几|哪个|哪种|请|简述|说说|介绍|解释|描述|实现|编写|设计|给定|求)', suffix))):
                        split_points.append(raw.find(plain) + m.start())
                    continue
                if int(m.group(1)) < 2:
                    continue
                option_prefix = bool(re.search(r'(?:^|\s)[A-F]\s+\S+\s*$', prefix))
                if not (option_prefix or prefix[-1] in "）)】」』。！？!?；;：:"):
                    continue
                candidate = suffix
                if not candidate:
                    nxt = raw_idx + 1
                    while nxt < len(source_lines) and not source_lines[nxt].strip():
                        nxt += 1
                    candidate = source_lines[nxt].strip() if nxt < len(source_lines) else ""
                if _inline_questionish(candidate):
                    qno_at = raw.find(plain) + m.start()
                    split_points.append(qno_at)
                    code_tail = re.search(
                        r'(?<=[。！？!?])\s+(?=\*\*(?:public|class|package|import|#include)\b|(?:public|class|package|import)\b)',
                        suffix)
                    if code_tail:
                        split_points.append(raw.find(plain) + m.end() + code_tail.start())
        end = pos + len(raw)
        if not split_points:
            lines.append(raw)
            starts.append(end)
        else:
            last = 0
            for point in sorted(set(split_points)):
                if point <= last:
                    continue
                lines.append(raw[last:point])
                starts.append(pos + point)
                last = point
            lines.append(raw[last:])
            starts.append(end)
        pos = end
    return lines, starts[:len(lines) + 1]


def _reclaim_stem_continuation(q_text: str, a_text: str, a_segs: list | None):
    """将因 Markdown/OCR 换行落入答案区的题干续行收回题目（review2）。

    仅处理强续接证据：题干末尾未完成，且下一非空答案行以括号内容或代码标识符
    续接（`（implements）` / `class）？`）。普通答案句、答案标签和新题标题不消费；
    a_segs 同步裁剪，保留原文偏移。
    """
    q = str(q_text or "").rstrip()
    if not q or not a_text:
        return q_text, a_text, a_segs
    if re.search(r"[。！？?!；;:]$", q):
        return q_text, a_text, a_segs
    lines = a_text.splitlines(keepends=True)
    if not lines:
        return q_text, a_text, a_segs
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return q_text, a_text, a_segs
    first = lines[i].strip()
    if re.match(r"^(?:答(?:案)?[：:]|解析[：:]|A[：:]|答案如下)", first, re.I):
        return q_text, a_text, a_segs
    q_nfkc = unicodedata.normalize("NFKC", q)
    first_nfkc = unicodedata.normalize("NFKC", first)
    open_parens = q_nfkc.count("(") - q_nfkc.count(")")
    strong_start = bool(re.match(
        r"^(?:[（(](?:implements|extends|concrete|abstract|interface|class|void|int|char|String|[A-Za-z_][\w .<>]*)[）)]"
        r"|[A-Za-z_][\w]*[）)]|class[）)])", first_nfkc, re.I))
    incomplete_suffix = bool(re.search(
        r"(?:是否可|是否能|是否会|可实现|可继承|具体类\s*[（(][^）)]*|接口\s*[（(][^）)]*)$", q_nfkc))
    if not (strong_start and (open_parens > 0 or incomplete_suffix
                              or not re.search(r"[。！？?!]$", q))):
        return q_text, a_text, a_segs
    consumed = i
    parts = [q.strip()]
    max_lines = 3
    while consumed < len(lines) and max_lines > 0:
        piece = lines[consumed].strip()
        if not piece:
            # OCR 常在英文类型名中间插空行（`(concrete` ↔ `class)？`）；
            # 仅当下一非空行明确补齐标识符/括号时才跨过。
            look = consumed + 1
            while look < len(lines) and not lines[look].strip():
                look += 1
            next_piece = unicodedata.normalize("NFKC", lines[look].strip()) if look < len(lines) else ""
            if (next_piece
                    and re.fullmatch(r"(?:[A-Za-z_][A-Za-z0-9_]*[)）][?？]?|[)）][?？]?)", next_piece)):
                consumed += 1
                continue
            if consumed == i:
                consumed += 1
                continue
            break
        if re.match(r"^(?:答(?:案)?[：:]|解析[：:]|\d{1,4}[.、．]|#{1,6}\s)", piece, re.I):
            break
        if _is_codeish(piece):
            break
        parts.append(piece)
        consumed += 1
        max_lines -= 1
        joined = " ".join(parts)
        normalized = unicodedata.normalize("NFKC", joined)
        if (re.search(r"[？?。]$", joined)
                and normalized.count("(") <= normalized.count(")")):
            break
        if consumed < len(lines):
            nxt = lines[consumed].strip()
            if nxt and re.match(r"^(?:答(?:案)?[：:]|解析[：:]|#{1,6}\s|\d{1,4}[.、．])", nxt):
                break
            nxt_nfkc = unicodedata.normalize("NFKC", nxt)
            if nxt and not (re.match(r"^(?:[）)]|[A-Za-z_][\w]*[）)]|class[）)])", nxt_nfkc, re.I)
                            or re.match(r"^[（(][A-Za-z_][\w .<>]*[）)]", nxt_nfkc)):
                break
    if len(parts) == 1:
        return q_text, a_text, a_segs
    remainder_start = consumed
    while remainder_start < len(lines) and not lines[remainder_start].strip():
        remainder_start += 1
    new_answer = "".join(lines[remainder_start:])
    new_segs = list(a_segs[remainder_start:]) if a_segs else a_segs
    return " ".join(parts), new_answer, new_segs


RE_WRAP_TERMINAL = re.compile(r"[。！？!?；;：:”』」）)】>\]]\s*$")


def _classify_lines(lines: List[str], toc_lines: set) -> List[str]:
    """第一遍·行分类（纯函数，2026-12-15 从 chunk() 抽出）。

    输入行列表与目录/大纲掩码，输出与行一一对应的 kind 列表。
    调用方仍可原地改写返回的列表（chunk() 会把层级节标题行改标 hier_section）。
    """
    kinds: List[str] = ["text"] * len(lines)
    # 只开不关的围栏（OCR / docx 转 md 常见）：奇数个 ``` 说明最后一个是未闭合开围栏。
    # 旧实现照样进代码态，其后所有题被并进上一题答案，而 coverage 仍报 1.0、probe 为空，
    # 诊断完全失明。未闭合点之后的行不再按代码态处理。
    fence_lines = [i for i, ln in enumerate(lines) if ln.strip().startswith("```")]
    unclosed_from = fence_lines[-1] if len(fence_lines) % 2 == 1 else None
    in_code = False
    for i, ln in enumerate(lines):
        s = ln.strip()
        if unclosed_from is not None and i >= unclosed_from:
            in_code = False
        elif s.startswith("```"):
            in_code = not in_code
            kinds[i] = "code"
            continue
        elif in_code:
            kinds[i] = "code"
            continue
        if i in toc_lines:
            kinds[i] = "toc"
            continue
        if s.startswith("|"):
            kinds[i] = "table"
            continue
        if s.startswith(">"):
            kinds[i] = "quote"
            continue
        numbered = _match_question(ln)
        numbered_question = bool(
            numbered and numbered[2] == "题号"
            and (RE_QEND.search(numbered[1]) or _has_question_intent(numbered[1])))
        if _is_codeish(s) and not numbered_question:
            kinds[i] = "code"
            continue
        if _is_promo(s):   # v2: 致谢/招聘广告短行；像题目的「广告系统设计」不剔
            kinds[i] = "ack"
            continue
        if _is_toc_line(s):
            kinds[i] = "toc"
            continue
        if RE_PAGE.match(s) and len(s) <= 30:
            kinds[i] = "page"
            continue
        if re.match(r'^#\s+\S', ln) and not RE_MD_NUM_HEADING.match(s):
            kinds[i] = "doc_header"
        # 配图段标题（convert 派生的结构段）：非文档头也非题，整段落 leftovers
        if re.match(r'^#{1,6}\s+配图', ln):
            kinds[i] = "doc_header"
    return kinds


def _is_watermark_candidate(t: str) -> bool:
    """水印候选：短正文行，且不是结构化标签/列表项/像题目的行。"""
    t = t.strip()
    if t.lower() in JUDGE_ANSWERS:      # 判断题答案不是水印（2026-12-05）
        return False
    return (0 < len(t) <= 12 and not t.endswith(("：", ":"))
            and not RE_LIST_ITEM.match(t) and not _looks_questionish(t))


def _detect_watermarks(lines: List[str], kinds: List[str]) -> set:
    """水印集合（纯函数）：≥3 次重复出现的水印候选短正文行。"""
    cnt = Counter(ln.strip() for i, ln in enumerate(lines)
                  if kinds[i] == "text" and _is_watermark_candidate(ln.strip()))
    return {t for t, c in cnt.items() if c >= 3}


def _dedupe_bounds_by_line(bounds: List[dict]) -> List[dict]:
    """F1-1：同一虚拟行只保留第一个 bound（纯函数，2026-12-15 从 chunk() 抽出）。

    裸题号分支（"33." 单独一行）会把**下一行 j** 登记为块起点；循环走到第 j 行时，
    "独立问句行"/"面试官"分支可能对同一行再 append 一次。两条 bound 指向同一行时，
    组装阶段首条的 end_line = bounds[bi+1]["line"] = 自身 → source_span 退化为零长、
    a_text 为空（849e1430 / e06807c2 / ea2ce5ac 实测）。保留先登记的那条（带 qid）。
    """
    seen: set = set()
    uniq: List[dict] = []
    for bd in bounds:
        if bd["line"] in seen:
            continue
        seen.add(bd["line"])
        uniq.append(bd)
    return uniq


def _rejoin_stem_continuations(lines: List[str], kinds: List[str], watermark: set,
                               bounds: List[dict]) -> Tuple[List[dict], set]:
    """D1 题干续行回接（纯函数，2026-12-15 从 chunk() 抽出）。

    悬空题干 + 问句形态短续行 → 并入题干。返回 (新 bounds, 被并入题干的行号集合 consumed)，
    consumed 由组装阶段继续使用（续行不再进答案、也不再算疑似漏题）。
    """
    n = len(lines)
    bound_lines = {bd["line"] for bd in bounds}
    consumed: set[int] = set()

    def _is_noise(j: int) -> bool:
        s = lines[j].strip()
        return (not s or kinds[j] in ("page", "toc", "ack")
                or (kinds[j] == "text" and s in watermark) or j in consumed)

    def _next_content(i: int) -> int:
        j = i + 1
        while j < n and _is_noise(j):
            j += 1
        return j

    rejoined: List[dict] = []
    bi = 0
    while bi < len(bounds):
        bd = bounds[bi]
        parts = list(bd["parts"])
        last_line = bd["line"]
        while True:
            j = _next_content(last_line)
            if j >= n or kinds[j] != "text":
                break
            if j in bound_lines:
                nb = bounds[bi + 1] if bi + 1 < len(bounds) else None
                if (nb is not None and nb["line"] == j and nb["style"] in ("问句", "标题")
                        and len(nb["parts"]) == 1
                        and all(_is_noise(k) for k in range(last_line + 1, j))
                        and _is_stem_continuation(parts[-1][1], lines[j])):
                    parts[-1] = (parts[-1][0], _join_stem(parts[-1][1], nb["parts"][0][1]))
                    consumed.add(j)
                    last_line = j
                    bi += 1
                    continue
                break
            if not _is_stem_continuation(parts[-1][1], lines[j]):
                break
            parts[-1] = (parts[-1][0], _join_stem(parts[-1][1], strip_bold(lines[j].strip())))
            consumed.add(j)
            last_line = j
        rejoined.append({"line": bd["line"], "parts": parts, "style": bd["style"]})
        bi += 1
    return rejoined, consumed


def _assemble_blocks(md_text: str, lines: List[str], starts: List[int], kinds: List[str],
                     watermark: set, bounds: List[dict], consumed: set,
                     hier_section_lines: set,
                     inline_tails: Dict[int, str], *,
                     qlist_mode: bool = False,
                     ) -> Tuple[List[dict], List[dict], List[Tuple[str, int]]]:
    """答案切分 + 组块（纯函数，2026-12-15 从 chunk() 抽出）。

    按 bounds 把文档切成块：答案区剔除页码/目录/水印/章节标题（→ leftovers），
    剔除后的行用 `starts` 映射回原文偏移（a_segs）。返回 (blocks, leftovers, head_drops)，
    head_drops 记录"题干后首行被当成水印/页码吞掉"的 (why, 行号)，供 coverage 外的答案丢失告警。
    """
    n = len(lines)
    total = starts[n]
    blocks: List[dict] = []
    leftovers: List[dict] = []
    head_drops: List[Tuple[str, int]] = []

    def emit_gap(lo_line: int, hi_line: int):
        """[lo_line, hi_line) 的非题内容 → leftovers（合并同类相邻行）。"""
        runs: List[Tuple[str, int, int]] = []
        for i in range(lo_line, hi_line):
            k = kinds[i]
            s = lines[i].strip()
            if not s and runs:
                runs[-1] = (runs[-1][0], runs[-1][1], i + 1)   # 空行并入当前 run
                continue
            why = {"page": "页码", "toc": "目录行", "doc_header": "文档头",
                   "section": "章节标题", "hier_section": "章节标题",
                   "quote": "引用块(来源)", "code": "块前代码", "table": "块前表格",
                   "ack": "致谢/广告"
                   }.get(k, None)
            if why is None:
                why = "水印" if (k == "text" and s in watermark) else "未识别正文"
            if runs and runs[-1][0] == why:
                runs[-1] = (why, runs[-1][1], i + 1)
            else:
                runs.append((why, i, i + 1))
        for why, a, b in runs:
            leftovers.append({"span": [starts[a], starts[b] if b < n else total], "why": why})

    cur_line = 0
    for bi, bd in enumerate(bounds):
        i = bd["line"]
        if i > cur_line:
            emit_gap(cur_line, i)
        end_line = bounds[bi + 1]["line"] if bi + 1 < len(bounds) else n
        # P0-2a：一级章节标题（# 新章节）是文档分节硬边界，其后的正文不属于
        # 上一题答案（S0060 串节）。把 end_line 收紧到该行；标题行与后续正文
        # 由下一轮 emit_gap 收进 leftovers（文档头），不进入本题 a_text。
        for k in range(i + 1, end_line):
            if kinds[k] == "doc_header" or k in hier_section_lines:
                end_line = k
                break
        b_start, b_end = starts[i], starts[end_line] if end_line < n else total
        # 答案区：剔除页码/目录行/水印（→ leftovers，span 保留在块区间内）
        inc, exc_runs, inc_idx = [], [], []
        # 题干后第一个非空行：答案形态时不受水印/页码规则影响（P1，2026-12-05）
        first_content = next((j for j in range(i + 1, end_line)
                              if j not in consumed and lines[j].strip()), None)
        for j in range(i + 1, end_line):
            if j in consumed:      # D1 续行已并入题干，不再进答案
                continue
            k = kinds[j]
            if j == first_content and _looks_like_answer_head(lines[j]):
                inc.append(lines[j])
                inc_idx.append(j)
                continue
            why = None
            if k == "page":
                why = "页码"
            elif k == "toc":
                why = "目录行"
            elif k == "section" or k == "hier_section":
                why = "章节标题"
            elif k == "ack":
                why = "致谢/广告"
            elif kinds[j] == "text" and lines[j].strip() in watermark:
                why = "水印"
            if why:
                # 纯题单文档（无答案）里，题与题之间的轮次/小节标题不是“答案被吞”，
                # 不计入 head_drops（仍进 leftovers 扣除区）。
                if j == first_content and not (qlist_mode and why == "章节标题"):
                    head_drops.append((why, j))
                if exc_runs and exc_runs[-1][0] == why and exc_runs[-1][2] == j:
                    exc_runs[-1] = (why, exc_runs[-1][1], j + 1)
                else:
                    exc_runs.append((why, j, j + 1))
            else:
                inc.append(lines[j])
                inc_idx.append(j)
        for why, a, b in exc_runs:
            leftovers.append({"span": [starts[a], starts[b] if b < n else total], "why": why})
        # 行级原文偏移：a_text 剔掉噪声行后长度会变，span 必须按"行 → 原文"映射（不能累计长度）
        a_segs = [(starts[j], starts[j + 1] if j + 1 < n else total) for j in inc_idx]
        a_text = "".join(inc).rstrip("\n")
        tail = inline_tails.get(i)
        if tail:
            a_text = tail + "\n" + a_text
            a_segs.insert(0, (starts[i], starts[i + 1]))
        # review2：强证据题干续行从答案区收回题干（a_segs 同步裁剪）。
        if bd["parts"]:
            rq, a_text, a_segs = _reclaim_stem_continuation(bd["parts"][-1][1], a_text, a_segs)
            bd["parts"][-1] = (bd["parts"][-1][0], rq)
        seg = md_text[b_start:b_end]
        for j, (qid, qtext) in enumerate(bd["parts"]):
            blocks.append({
                "qid": qid,
                "q_text": qtext,
                "a_text": a_text if j == len(bd["parts"]) - 1 else "",
                "style": bd["style"] if j == 0 else "题号",
                "source_span": [b_start, b_end],
                "a_segs": a_segs,
                "icons": RE_IMG.findall(seg),
            })
        cur_line = end_line
    if cur_line < n:
        emit_gap(cur_line, n)
    return blocks, leftovers, head_drops


@dataclass(frozen=True)
class ChunkStrategy:
    """文档形态判定结果：`chunk()` 据此分发整篇题单扫描策略，避免主循环里叠布尔分支。"""

    mode: str          # "bullet_qlist" | "colon_qlist" | "default"
    exam_mode: bool
    coding_exam: bool
    qlist_doc: bool
    qlist_para_gap: int = 2

    @property
    def is_qlist(self) -> bool:
        return self.mode in ("bullet_qlist", "colon_qlist")


def detect_chunk_strategy(lines: Sequence[str]) -> ChunkStrategy:
    # 试卷/真题型文档：空括号、下划线、A-D 选项行密集，编号行默认是题。
    # 只用绝对计数：实测加密度条件会让 4 篇长题库（87e8e690/496d8f48/34cf2454/65c8c775）
    # 丢掉 182 道真题并把答案片段提成题，净损失远大于收益（2026-12-05 消融）。
    exam_mode = sum(1 for ln in lines if RE_BLANK_OR_OPTION.search(ln)) >= 8
    # T38（docs/61）：编程题题库的陈述句题干后紧跟 示例/输入描述/输出描述，这类文档的
    # 编号陈述句是题，不能按答案列表降级。
    coding_exam = _is_coding_doc(lines)
    qlist_doc = _is_question_list_doc(lines)
    # 12-19 复核：两种整篇题单门控（`- ` 列表题 / `1：` 冒号编号），只对命中文档启用；
    # bullet 命中优先于 colon。
    if _is_bullet_qlist_doc(lines):
        mode = "bullet_qlist"
    elif _is_colon_qlist_doc(lines):
        mode = "colon_qlist"
    else:
        mode = "default"
    qlist_para_gap = _qlist_para_gap(lines) if mode != "default" else 2
    return ChunkStrategy(
        mode=mode,
        exam_mode=exam_mode,
        coding_exam=coding_exam,
        qlist_doc=qlist_doc,
        qlist_para_gap=qlist_para_gap,
    )


def _scan_bullet_qlist_lines(
    lines: Sequence[str],
    kinds: List[str],
    bounds: List[dict],
    qlist_consumed: set,
    qlist_para_gap: int,
) -> None:
    """`- ` 整篇题单策略：逐行归类并直接产出题界（契约同原 `chunk()` 内嵌分支）。"""
    bullet_cont_ok = False
    bullet_in_answer = False
    bullet_parent_indent: Optional[int] = None
    bullet_parent_is_q = False
    blank_run = 0
    for i, ln in enumerate(lines):
        s0 = ln.strip()
        if not s0:
            blank_run += 1
            if blank_run >= qlist_para_gap:
                bullet_cont_ok = False
            continue
        blank_run = 0
        bm = RE_BULLET_LINE.match(ln)
        if bm:
            b_indent = _bullet_indent(ln)
            if (bullet_parent_indent is not None
                    and b_indent >= bullet_parent_indent + QLIST_SUB_INDENT):
                # 嵌套子列表：题下的答案要点（父条目成题）或叙述/技能行的附属行（不成题）。
                # 不新开题、不复位 bullet_in_answer 之外的题单状态。
                if bullet_parent_is_q:
                    if kinds[i] == "section":
                        kinds[i] = "text"
                    bullet_in_answer = True
                else:
                    kinds[i] = "section"
                bullet_cont_ok = False
                continue
            body = bm.group(1).strip()
            bullet_in_answer = False
            bullet_parent_indent = b_indent
            if _is_narrative_bullet(body) or RE_BULLET_SKILL.match(body):
                kinds[i] = "section"
                bullet_cont_ok = False
                bullet_parent_is_q = False
            else:
                bounds.append({"line": i, "parts": [(None, body)], "style": "标题"})
                bullet_cont_ok = True
                bullet_parent_is_q = True
            continue
        if _is_round_header(s0) or _looks_section_line(s0) or _is_qlist_fig_or_rule(s0) or RE_BOLD_LINE.match(s0):
            kinds[i] = "section"
            bullet_cont_ok = False
            bullet_in_answer = False
            bullet_parent_indent = None
            bullet_parent_is_q = False
            continue
        if bullet_in_answer:
            if kinds[i] == "section":
                kinds[i] = "text"
            continue
        if RE_ANSWER_LEAD.match(s0):
            if kinds[i] == "section":
                kinds[i] = "text"
            bullet_cont_ok = False
            bullet_in_answer = True
            continue
        if bullet_cont_ok and bounds and kinds[i] in ("text", "code"):
            qid, prev = bounds[-1]["parts"][-1]
            prev_s = prev.rstrip()
            # 上一条已是完整问句（问号收尾）或两条都是短标签（如“自我介绍”后接
            # 小标题“计算机网络”）时不接续，按章节行处理，避免把标题拼进题干。
            if (prev_s.endswith(("?", "？", "!", "！", "。"))
                    or (len(prev_s) <= 8 and len(s0) <= 8)):
                kinds[i] = "section"
                bullet_cont_ok = False
                continue
            bounds[-1]["parts"][-1] = (qid, _join_stem(prev, s0))
            kinds[i] = "section"            # 已并入题干：不再进答案区
            qlist_consumed.add(i)
            continue
        kinds[i] = "section"
        bullet_cont_ok = False
        bullet_in_answer = False


def _scan_colon_qlist_lines(
    lines: Sequence[str],
    kinds: List[str],
    bounds: List[dict],
    qlist_consumed: set,
    qlist_para_gap: int,
) -> None:
    """`1：` 整篇题单策略：逐行归类并直接产出题界（契约同原 `chunk()` 内嵌分支）。"""
    colon_cont_ok = False
    colon_in_answer = False
    blank_run = 0
    for i, ln in enumerate(lines):
        s0 = ln.strip()
        if not s0:
            blank_run += 1
            if blank_run >= qlist_para_gap:
                colon_cont_ok = False
            continue
        blank_run = 0
        cm = RE_COLON_NUM.match(ln)
        if cm and len(cm.group(2).strip()) >= 4:
            qid = int(cm.group(1))
            bounds.append({"line": i, "parts": [(qid, cm.group(2).strip())], "style": "题号"})
            colon_cont_ok = True
            colon_in_answer = False
            continue
        if _is_round_header(s0) or _looks_section_line(s0) or _is_qlist_fig_or_rule(s0) or RE_BOLD_LINE.match(s0):
            kinds[i] = "section"
            colon_cont_ok = False
            colon_in_answer = False
            continue
        if colon_in_answer:
            if kinds[i] == "section":
                kinds[i] = "text"
            continue
        if RE_ANSWER_LEAD.match(s0):
            if kinds[i] == "section":
                kinds[i] = "text"
            colon_cont_ok = False
            colon_in_answer = True
            continue
        if colon_cont_ok and bounds and kinds[i] in ("text", "code"):
            qid, prev = bounds[-1]["parts"][-1]
            bounds[-1]["parts"][-1] = (qid, _join_stem(prev, s0))
            kinds[i] = "section"
            qlist_consumed.add(i)
            continue
        kinds[i] = "section"
        colon_cont_ok = False
        colon_in_answer = False


def chunk(md_text: str, *, split_long: bool = True) -> Dict:
    lines, starts = _split_inline_hierarchical_lines(md_text)
    n = len(lines)
    total = starts[n]
    strategy = detect_chunk_strategy(lines)
    exam_mode = strategy.exam_mode
    coding_exam = strategy.coding_exam
    qlist_doc = strategy.qlist_doc
    # 句中问号行被摘掉的尾巴（行号 → 文本），组块时放回答案区首行。
    inline_tails: Dict[int, str] = {}
    # head_drops（题干后首行被当成水印/页码吞掉的记录）由 _assemble_blocks 产出。

    # ---- 第一遍：行分类 ----
    toc_lines = _toc_mask(lines)
    toc_lines |= _local_outline_mask(lines, toc_lines)
    kinds: List[str] = _classify_lines(lines, toc_lines)

    # ---- 水印 ----
    watermark = _detect_watermarks(lines, kinds)

    # ---- 第二遍：题块起点 ----
    bounds: List[dict] = []
    dropped: List = []          # 疑似漏题诊断（评审 #3）：跳号无问号未成题的行 span
    # 诊断（不改切题结果）：_match_question 命中的行号，组装后据此统计"编号行未成题"。
    qnum_hit_lines: List[int] = []
    # 裸题号行（"33." 单独一行）本身不成题，但武装了下一行成题——不算"未成题"。
    qnum_armed: set = set()
    hier_section_lines: set = set()   # F3b：层级节标题硬边界行（组装时收紧 end_line）
    last_qid: Optional[int] = None
    prev_blank = True
    last_problem_mark = False   # v2 增强：问题N 纯标记行武装紧随的独立问句行
    list_active = False         # 普通编号列表：1. 原子性 / 4. 持久性 不是题
    list_pending = False        # 上一行是“如下/以下/四个要素”等列表引导
    last_hier_was_section = False   # F3：上一个层级行是否被判为章节（章节运行上下文）
    next_nonblank = 0               # #82：连续空行 run 的下一个非空行缓存（只扫一次）
    qlist_consumed: set = set()     # 题单折行续段：已并入题干，组装时不再进答案区/算丢行
    if strategy.is_qlist:
        if strategy.mode == "bullet_qlist":
            _scan_bullet_qlist_lines(
                lines, kinds, bounds, qlist_consumed, strategy.qlist_para_gap)
        else:
            _scan_colon_qlist_lines(
                lines, kinds, bounds, qlist_consumed, strategy.qlist_para_gap)
    # 整篇题单由独立策略扫描完毕，通用行分类主循环不再参与（空序列 == 零次迭代）。
    scan_lines: Sequence[str] = () if strategy.is_qlist else lines
    for i, ln in enumerate(scan_lines):
        if kinds[i] != "text" or ln.strip() in watermark:
            # 页码/目录/页眉/水印只是"扣除区"，不能消费块级空行；否则 `12\n3. 下一题`
            # 会把空行前置条件清掉，导致下一题被并进上一题。
            if not ln.strip():
                prev_blank = True
            elif kinds[i] in ("doc_header", "section"):
                prev_blank = True     # 标题/文档头/章节也是块边界，下一行可新开题
            elif kinds[i] == "hier_section":
                # F3b 层级节标题：不武装 prev_blank——紧随的顺延题号行
                # （“1.1.6 如果需要笔试…”）不是新题，避免备战面试散行成题。
                pass
            elif kinds[i] == "code":
                # 代码区不重置题号：同一节里“函数代码 + 下一题”仍应连续可识别。
                pass
            last_problem_mark = False
            continue
        s = ln.strip()
        if not s:
            prev_blank = True
            last_problem_mark = False
            # 空行后如果接的是列表项，说明列表还在继续；
            # 上一行没有句末标点（跨行断句）时也视为列表续行。
            # #82：连续空行 run 只扫一次——next_nonblank 缓存 run 边界，
            # 否则 B 条连续空行会做 O(B²) 次前向扫描。
            if i + 1 >= next_nonblank:
                j = i + 1
                while j < n and not lines[j].strip():
                    j += 1
                next_nonblank = j
            else:
                j = next_nonblank
            nxt = lines[j].strip() if j < n else ""
            # 评审 T64：i==0 时 `lines[i - 1]` 会回绕到文档末行；加边界保护。
            # 当前无实际后果（list_active 在第一题之前恒为 False），属潜伏索引错位。
            prev_open = bool(i > 0 and lines[i - 1].strip() and not lines[i - 1].strip().endswith(
                ("。", "！", "？", "；", ".", "!", "?", ";", "）", ")")))
            nxt_is_list = bool(nxt and RE_LIST_ITEM.match(nxt) and not nxt.startswith("#"))
            nxt_is_q = bool(nxt and (_is_qline(nxt) or _is_question_heading(nxt)))
            if nxt_is_q:
                prev_open = False
            if not (nxt_is_list or prev_open):
                list_active = False
            continue
        # D3 大题说明行：重置题号上下文，整行不产题（带问号收尾的真题目除外）
        if RE_EXAM_SECTION.search(s) and not re.search(r'[?？]\s*$', s):
            last_qid = None
            list_active = False
            list_pending = False
            prev_blank = True
            last_problem_mark = False
            continue
        # F3（金标 S0537/S0549 E_ANSWER_BLEED）：PDF 行粘连的层级节标题
        # （“2.4.2 说⼀下Java对象的创建过程下图便是…”）。层级号 ≥2 段不会出现在
        # 答案内部列举（答案用 1. 2. / ①②③），因此按边界处理：有问句语义 → 成题；
        # 否则章节硬边界（内容归 leftovers）。若不拦截，_match_nested_number 会给出
        # (末段号, 题文, 题号)，prev_blank=False 时整节内容被吸入上一题答案。
        # 顺延例外：题区里的顺延层级行（“2.2.4 HashMap 和 HashSet区别…”）沿用旧
        # 路径成题；但若上一个层级行已被判为章节（备战面试建议块 1.1.5→1.1.9），
        # 章节运行中的顺延兄弟行同样按章节处理，避免建议散行成题。
        hm = RE_HIER_NUM.match(s)
        hier_tail = int(hm.group(1).split(".")[-1]) if hm else None
        sequential_hier = (prev_blank and hier_tail is not None
                           and last_qid is not None and hier_tail == last_qid + 1)
        # B6（2026-12-05）：层级编号题单 run——整篇是题单（`_is_question_list_doc`）且上一题
        # 之后没有答案正文时，本行是并列的题而不是"章节标题"。`4.1.1 String 类能被继承吗，
        # 为什么。` 这类行 `_has_question_intent` 判 False（`String` 触发 _is_codeish），
        # 落进下面的 hier_section 分支，整篇题单只切出第一题（腾讯篇/华为篇/京东篇实测
        # 0~1 题）。两版只靠行级谓词的规则已被全量实测否决（弱题 3216→7838、答案正文丢
        # 10.6 万字、打破两条既有结构测试）。行内粘连题号的行让路给 R9，不在这里吞整行。
        if (qlist_doc and hm and bounds and len(hm.group(2).strip()) >= 4
                and _no_answer_body_between(lines, bounds[-1]["line"], i)
                and _is_qlist_line(hm.group(2).strip())
                and not RE_GLUED.search(hm.group(2).strip())):
            bodies = _hier_glued_bodies(hm.group(2).strip())
            kept = [b for b in bodies if len(b) >= 4]
            if len(kept) != len(bodies):
                # L5：有片段短到不成题（"对比 1.2.3 和 1.2.4 两个版本" → ['对比','和',…]）时
                # 宁可不拆、整行当一个题干，也不要静默把字丢掉。
                kept = [hm.group(2).strip()]
            if kept:
                bounds.append({"line": i, "parts": [(None, b) for b in kept], "style": "标题"})
                last_hier_was_section = False
                list_active = False
                list_pending = False
                prev_blank = False
                last_problem_mark = False
                continue
        if (hm and len(hm.group(2).strip()) >= 4
                and not _has_question_intent(hm.group(2).strip())
                and not [m for m in re.finditer(r"\d{1,3}(?:\.\d{1,3}){2,}", s)
                         if m.start() > 0]
                and not (last_qid is None
                         or (sequential_hier and not last_hier_was_section))):
            body = hm.group(2).strip()
            # ponytail: 枚举型短标题（“HTTP⻓连接,短连接”）按题处理；若未来
            # 出现误判（逗号开头的非题短行），再升级为动词开头黑名单。
            if ((_is_question_heading(body) and len(body) <= 60
                    and not re.search(r"[。！；]", body))
                    or (len(body) <= 40 and re.search(r"[，,、]", body)
                        and not re.search(r"[。！？；]", body)
                        and not body.endswith(("：", ":")))):
                # 标题语义（“HashMap 的底层实现原理”）：成题；last_qid 不动，
                # 保持旧的顺延跟踪，避免级联（后续 qid==1 行被误判新题）。
                # 整句（含 。！；）不是标题，如“搞清楚…哪些⽅向的问题吧！”。
                bounds.append({"line": i, "parts": [(None, body)], "style": "标题"})
                last_hier_was_section = False
            else:
                # 章节说明（“说⼀下Java对象的创建过程下图便是…”）：硬边界，
                # 行与后续正文归 leftovers，不再吸入上一题答案。用独立 kind
                # 而非 "section"：不武装 prev_blank（见上文行类型循环）。
                kinds[i] = "hier_section"
                hier_section_lines.add(i)
                last_hier_was_section = True
            list_active = False
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        if hm:
            last_hier_was_section = False   # 走旧路径的层级行：题区上下文
        q = _match_question(ln)
        if q is not None:
            qnum_hit_lines.append(i)   # 诊断用：是否成题在组装后统一判定
        if q is None:
            # F4a（金标 075 分⻚/分段）：PDF 粘连的“节标题+面试官问句”整行，
            # 题号被 RE_DECIMAL 吞掉后真问题随行丢失/被吸入上一题答案。
            # 剥出面试官问句部分成题，节标题前缀丢弃。
            m_iv = re.search(r'(?:⾯试官|面试官|追问|继续问|接着问)\s*[：:]\s*(.+)$', s)
            if m_iv and _is_qline(m_iv.group(1).strip()):
                qt, tail = _trim_question_text(m_iv.group(1).strip())
                if tail:
                    inline_tails[i] = tail
                bounds.append({"line": i,
                               "parts": [(None, qt)],
                               "style": "问句"})
                list_active = False
                list_pending = False
                prev_blank = False
                last_problem_mark = False
                continue
            # 无编号章节标题（面经里的“阿里二面/HR面”）重置题号上下文：
            # 下一节的 1. 虚函数/2. ... 不能被上一节的 20 判成列表。
            if _looks_section_line(s):
                last_qid = None
                list_active = False
                list_pending = False
                prev_blank = True
                last_problem_mark = False
                continue
            # 列表引导行（“如下/以下/包括/四个基本要素/BATJ 的 4 个点”）
            if len(s) <= 160 and RE_LIST_LEAD.search(s) and not RE_LIST_ITEM.match(s):
                list_pending = True
            # 列表项可能跨行（“过 / 废的方法。”），非编号续行不能结束列表状态。
            # 真正的题边界会在下方 new_q 分支重置 list_active。
            # v2 增强（2026-11-17）：问题N 纯标记行（`问题一` / `问题一：`）→ 武装下一行
            pm = RE_PROBLEM_N.match(s)
            if pm and not pm.group(2).strip():
                last_problem_mark = True
                prev_blank = False
                continue
            # v2 增强：独立问句行（含整行粗体剥壳）成为块起点——与 _split_answers 的
            # R2' 同口径（空行前置或问题N 武装；非列表项、非小数、长度受限）。
            # 解锁讲解型 md（面向字节/连环炮系列：无数字题号，题干即独立问句行）。
            inner = strip_bold(s)
            fill_blank_question = bool(re.search(r'_{2,}', inner) and _is_qline(inner))
            standalone = (7 < len(inner) <= 160
                    and not RE_LIST_ITEM.match(inner) and not RE_DECIMAL.match(inner)
                    and (not inner.rstrip().endswith(("：", ":")) or fill_blank_question)
                    and not _is_codeish(inner) and not _is_wrapped_tail(inner))
            if standalone and (
                    ((prev_blank or last_problem_mark)
                     and (_is_qline(inner) or _is_standalone_question_intent(inner)))
                    or _is_strong_qline(inner)):
                qt, tail = _trim_question_text(inner)
                if tail:
                    inline_tails[i] = tail
                bounds.append({"line": i, "parts": [(None, qt)], "style": "问句"})
                list_pending = False
                list_active = False
            last_problem_mark = False
            prev_blank = False
            continue
        qid, qtext, style = q
        qtext = re.sub(r'^\d{1,4}\s*[，,]\s*', '', qtext)
        qtext = qtext.replace("**", "").strip().lstrip("、，,。；;：:")
        qtext = _strip_explanation_tail(qtext)
        # 漏网目录行（“…并解释含义１１０”“…等操作１９０”）：全角页码不是题干。
        qtext = RE_TOC_PAGE_TAIL.sub("", qtext).strip()
        # “查看文件内容有哪些命令？答案：…”：问号后是答案引导，不是题干。
        # 与主通道同一函数：答案引导 / 正文解释切下并入答案；仍是问句的尾巴留在题干
        # （“Math.round(11.5) 等于多少？Math.round(-11.5) 等于多少”）。目录行不动。
        if not RE_TOC_DOTS.search(qtext):
            qt, tail = _trim_question_text(qtext)
            if tail:
                inline_tails[i] = tail
            qtext = qt
        if style == "题号" and not qtext:
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n:
                nxt = lines[j].strip()
                if _is_promo(nxt):
                    j += 1
                    while j < n and not lines[j].strip():
                        j += 1
                    nxt = lines[j].strip() if j < n else ""
                if (len(nxt) >= 4 and _inline_questionish(nxt)
                        and not _match_question(nxt) and not RE_LIST_ITEM.match(nxt)):
                    kinds[i] = "section"
                    # 与主通道同口径：题干行里的答案引导/正文解释尾巴切下并入答案。
                    # 以前这条 bound 之后，第 j 行还会被"独立问句行"分支再 append 一次
                    # （同一行两个 bound → 首条 span 退化为零长、答案为空），trim 由第二次
                    # append 负责；F1-1 去掉重复 bound 后只保留本条，trim 必须在这里做。
                    stem = nxt
                    if not RE_TOC_DOTS.search(nxt):
                        stem, tail = _trim_question_text(nxt)
                        if tail:
                            inline_tails[j] = tail
                    bounds.append({"line": j, "parts": [(qid, stem)], "style": "题号"})
                    qnum_armed.add(i)
                    last_qid = qid
                    prev_blank = False
                    list_active = False
                    list_pending = False
                    last_problem_mark = False
                    continue
            kinds[i] = "section"
            following = lines[j].strip() if j < n else ""
            if (qid is not None and last_qid is not None and qid == last_qid + 1
                    and following and not _match_question(following)
                    and not RE_LIST_ITEM.match(following) and not _is_codeish(following)):
                last_qid = qid
            prev_blank = True
            last_problem_mark = False
            continue
        # F5c（金标 028 S0348）：叙述行“1、上来照例还是问了问项目：”
        # 有题号但整行是面经叙事，不是题；成题会偷走后面的叙述内容。
        # 结尾标点是面经叙述的常见收束（：/；），两者都按叙述行拦。
        if (style == "题号" and RE_NARRATIVE_LEAD.search(qtext)
                and qtext.rstrip().endswith(("：", ":", "；", ";"))
                and not re.search(r"[?？]", qtext)):
            kinds[i] = "section"
            last_qid = None
            list_active = False
            list_pending = False
            prev_blank = True
            last_problem_mark = False
            continue
        if style == "标题":
            # 章节标题（“MyBatis 面试题”“Java 并发编程（一）”）不是题；只有带
            # 提问语义的标题（“什么是 JVM？”）才作为标题题块。
            if (_is_codeish(qtext)
                    or re.match(r'^(?:有一点|注意|总结|如下|以下|主要|首先|其次|最后)', qtext)
                    or not _is_question_heading(_heading_probe(lines, i, qtext))):
                # review2：真章节标题是硬边界——结束当前答案、重置题号，
                # 并进 leftovers(章节标题) 参与 coverage 扣除；答案小节标题仍留答案区。
                if (s.startswith("# ") or _looks_section_line(qtext)
                        or "面试题" in qtext or _is_section_title(qtext)):
                    kinds[i] = "section"
                    last_qid = None
                list_active = False
                list_pending = False
                prev_blank = True
                last_problem_mark = False
                continue
            bounds.append({"line": i, "parts": [(None, qtext)], "style": "标题"})
            last_qid = qid if qid is not None else 0
            list_active = False
            list_pending = False
            prev_blank = True
            last_problem_mark = False
            continue
        # 普通编号列表（ACID 的 1./2./3./4.）在“列表引导”后不是题。
        # 另一个来源：上一题后面紧跟的无标题编号行（答案里的 1、2、3、…），
        # 若没有提问语义，默认是答案列表；显式 Markdown 编号标题不受此限。
        md_num_heading = bool(RE_MD_NUM_HEADING.match(s))
        bold_only_heading = bool(re.match(r'^\s*\*\*', s) and re.search(r'\*\*\s*$', s))
        chinese_num_item = bool(re.match(r'^\s*[一二三四五六七八九十]+[、.．]', s))
        if (chinese_num_item and not _is_question_heading(qtext)
                and len(qtext.strip()) <= 20):
            list_active = False
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        # Markdown 编号标题/加粗小标题如果是“知识点汇总/本地方法栈”这类答案小节，
        # 不是新题。显式编号且题号连续时仍按题处理（030 这类整篇 ## N、题）；
        # 非连续编号只有带提问语义才作为题边界（073 的 q11/q12）。
        answer_label = bool(re.match(
            r'^(?:知识点|总结|汇总|详解|概述|简介|本地方法栈|程序计数器|方法区|虚拟机栈|堆|栈)$',
            qtext.strip()))
        # review2：明确问句/任务语义优先于题号连续性（跨章节跳号不再吞题）。
        explicit_question = _has_question_intent(qtext)
        probe_qtext = _heading_probe(lines, i, qtext)
        if probe_qtext != qtext and _has_question_intent(probe_qtext):
            explicit_question = True
        # B6（2026-12-05）：单级编号题单 run——判据同层级编号分支：整篇是题单且上一题之后
        # 没有答案正文。无空行分隔的 `1. / 2.` 题单此前会把后续行吸进上一题答案，coverage
        # 仍报满。题干里粘连后续题号时仍按 R9 拆成多题，不整行吞掉。
        if (qlist_doc and bounds and not md_num_heading
                and not answer_label and not _is_section_title(qtext)
                and _no_answer_body_between(lines, bounds[-1]["line"], i)
                and _is_qlist_line(qtext)):
            parts = _glued_parts(qid, qtext)
            bounds.append({"line": i, "parts": parts, "style": "题号"})
            last_qid = parts[-1][0]
            list_active = False
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        # 编号陈述句不是题（“3. PriorityBlockingQueue：支持优先级排序的无界阻塞队列。”
        # “1、这是我人生第一场群面，真的慌…”）：无提问语义的陈述句按答案列表处理，
        # 留在父题答案里。试卷型文档的编号默认是题（题干常是无问词的陈述），不拦。
        # 文档还没有任何题时不拦：此时没有父题可挂，降级 = 整篇 0 题、正文进 leftovers
        # （华为/百度编程题真题整篇丢失）。
        if (not md_num_heading and not exam_mode and not coding_exam and bounds
                and _is_declarative_item(qtext)):
            kinds[i] = "list"
            # 沿用原有的“父题下重启编号 = 答案列表”判定：已在列表里或题号不大于父题
            # （`## 2、题` 下的 `1、…2、…3、…`）保持列表态，否则逐行独立判定。
            list_active = bool(list_active or (last_qid is not None and prev_blank
                                               and qid is not None and qid <= last_qid))
            # 题号照常推进：后续同层级的无语义编号行按“父题下重启编号”留在答案里，
            # 不会因为本题不成题而顺延编号级联成题（`九、跳表`）。
            if qid is not None and (last_qid is None or qid > last_qid):
                last_qid = qid
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        # F4b（金标 075 分⻚/分段）：qnorm<6 且冒号结尾的顺延编号标题
        # （“## 2. 区别 ：”）是答案小节标签，不是题——留在父题答案，否则
        # 碎片题偷走答案后半。_is_question_heading 会因“区别”关键词放行，
        # 故在 new_q 之前拦。无冒号的短标题（“下一题”）不受影响。
        if (md_num_heading and _qnorm_len(qtext) < 6
                and qtext.rstrip().endswith(("：", ":"))
                and not explicit_question):
            list_active = False
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        # 显式 Markdown 编号题头（`## 11. Oracle JDK 和 OpenJDK 的对比`）即使没有
        # 问词也是题；答案小节/章节标题除外。答案要点会在父题下重启编号
        # （`## 1、只有一个文件 dump.rdb…` 紧跟 `## 38、…？`），qid<=last_qid
        # 且无问句/任务语义的是答案小节，不是新题；首个题头或顺延编号才按题头处理。
        answer_subpoint_restart = (
            last_qid is not None and qid is not None
            and qid <= last_qid and not explicit_question)
        # F5（金标 S0517/S0533）：Markdown 编号标题成题需要最低问句/标题
        # 语义（_heading_questionish）。强语义（问号/问词/标题型问句）直接
        # 成题（旧行为）；短名词短语只在非答案小节语境成题；无语义的短行
        # 留父题答案（旧行为）；节头+说明句（“## 6. ⼀个简单的线程池Demo…
        # 为了让⼤家更清楚…”）是章节硬边界，行归 leftovers，防答案 bleed。
        if md_num_heading:
            # 编号标题行无论去向（成题/吸收进父题答案/章节硬边界）都单调推进
            # last_qid：下游 answer_subpoint_restart 与 F3b 顺延守卫都依赖它，
            # 不推进会让后续层级行/编号行逃逸成题（T5 实测）。粘连整行
            # （“## 1. 编程式…2. 声明式…”）推进到行内最大题号——HEAD 中
            # 这些 part 是独立题、会把 last_qid 推到最大值，吸收后须等价。
            adv = qid
            for m in RE_GLUED.finditer(qtext):
                if int(m.group(1)) > adv:
                    adv = int(m.group(1))
            if adv is not None and (last_qid is None or adv > last_qid):
                last_qid = adv
            heading_q = _heading_questionish(_heading_probe(lines, i, qtext))
            strong_q = bool(heading_q and (
                    RE_QEND.search(qtext) or _has_question_intent(qtext)
                    or RE_QUESTION_SUFFIX.search(qtext)
                    or _is_question_heading(qtext)))
            if not heading_q:
                # R9 粘连整行（“junit 用法…2. 分布式锁”）要到 new_q 才拆分；
                # 拆分后任一部分有语义，整行仍按题走。
                parts, cur_qid, seg_start = [], qid, 0
                for m in RE_GLUED.finditer(qtext):
                    num = int(m.group(1))
                    if num == cur_qid + 1:
                        parts.append(qtext[seg_start:m.start(1)].rstrip())
                        cur_qid, seg_start = num, m.start(1)
                parts.append(qtext[seg_start:].rstrip())
                # R9 尾部 part 保留题号前缀（“2. 分布式锁”），判定前剥掉。
                heading_q = any(_heading_questionish(
                    re.sub(r'^\d{1,4}\s*[.、．]\s*', '', p)) for p in parts)
            if heading_q and (strong_q
                    or (not answer_subpoint_restart and not answer_label
                        and not _is_section_title(qtext)
                        and not RE_LIST_INTRO.search(qtext.strip()))):
                pass  # 落 new_q（旧行为）
            elif (answer_subpoint_restart or answer_label
                    or _is_section_title(qtext)
                    or RE_LIST_INTRO.search(qtext.strip())
                    or len(qtext.strip()) <= 40):
                list_active = False
                list_pending = False
                prev_blank = False
                last_problem_mark = False
                continue
            else:
                # 章节硬边界；不动 last_qid/prev_blank——T5 实测重置会绕过
                # F3b 的 last_qid 守卫，让后续层级行级联成题。
                kinds[i] = "hier_section"
                hier_section_lines.add(i)
                list_active = False
                list_pending = False
                prev_blank = False
                last_problem_mark = False
                continue
        if bold_only_heading and not md_num_heading and not _is_question_heading(qtext):
            list_active = False
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        implicit_list = (last_qid is not None and prev_blank and not md_num_heading
                         and (qid <= last_qid or last_qid == 0)
                         and not _is_list_item_question(qtext))
        # 已进入编号列表：后续编号行默认是答案列表项；
        # 只有明确以问号收尾（“2. 什么是…？”）才保留为题。
        # D3 例外：空行前置 + 强提问语义行首的编号子题不被列表状态吞掉。
        strong_subq = (prev_blank and RE_STRONG_QSTART.match(qtext)
                       and not qtext.rstrip().endswith(("：", ":"))
                       and _qnorm_len(qtext) >= 6)
        if (list_active and RE_LIST_ITEM.match(s) and not md_num_heading
                and not qtext.rstrip().endswith(("?", "？")) and not strong_subq
                and not explicit_question):
            list_active = True
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        if (not md_num_heading and (list_active or list_pending or implicit_list)
                and not qtext.rstrip().endswith(("?", "？")) and not strong_subq
                and not explicit_question and not _is_list_item_question(qtext)):
            list_active = True
            list_pending = False
            prev_blank = False
            last_problem_mark = False
            continue
        list_pending = False
        list_active = False
        new_q = False
        if RE_PROBLEM_N.match(s):
            new_q = True          # 问题N：作者显式标记的题号，不依赖空行/递进口径
        elif md_num_heading:
            new_q = True          # 显式 Markdown 编号标题：无条件新题边界
        elif explicit_question:
            new_q = True          # review2：明确问句/任务语义优先于题号连续性
        elif last_qid is None:
            new_q = True
        elif prev_blank:
            # 新题（独立行）一律要求空行前置；行内递进由 R9 粘连拆分处理。
            if qid == last_qid + 1:
                new_q = True
            elif qid == 1 and re.search(r'[?？]', qtext):
                new_q = True          # 分节重启
            elif qid > last_qid + 1 and re.search(r'[?？]\s*$', qtext):
                new_q = True          # 跳号且问号收尾
        if new_q:
            # R9 标题粘连拆分
            parts = _glued_parts(qid, qtext)
            bounds.append({"line": i, "parts": parts, "style": "题号"})
            last_qid = parts[-1][0]
        elif qid is not None and prev_blank and qid > last_qid:
            # 疑似漏题（评审 #3）：空行前置 + 题号向前跳 + 无问句语义，且未被
            # 列表/新题机制吸收——跳号无问号的题干按现有规则不成题，会并入
            # 上一题答案区（bleed）。不改变切分行为，仅记录供 chunk_v2 自检报警。
            dropped.append([starts[i], starts[i + 1]])
        prev_blank = False
        last_problem_mark = False

    # ---- F1-1：同一虚拟行只保留第一个 bound ----
    bounds = _dedupe_bounds_by_line(bounds)

    # ---- D1 题干续行回接：悬空题干 + 问句形态短续行 → 并入题干 ----
    bounds, consumed = _rejoin_stem_continuations(lines, kinds, watermark, bounds)
    consumed |= qlist_consumed

    # ---- 组块 + leftovers（答案切分）----
    blocks, leftovers, head_drops = _assemble_blocks(
        md_text, lines, starts, kinds, watermark, bounds, consumed,
        hier_section_lines, inline_tails,
        qlist_mode=strategy.is_qlist)

    # 诊断（不改切题结果）：`_match_question` 命中却最终没有成为任何 bound、也没被
    # D1 续行回接消费掉的编号行。规模大但成因杂（章节说明 / 答案列举 / hier_section
    # 硬边界），只计数透出，供人工补题清单与重抽前风险评估使用。
    bound_line_set = {bd["line"] for bd in bounds}
    unrecognized_numbered = [
        [starts[i], starts[i + 1] if i + 1 < n else total]
        for i in qnum_hit_lines
        if i not in bound_line_set and i not in consumed and i not in qnum_armed
        and kinds[i] not in ("page", "toc", "ack")
    ]

    if not split_long:
        # v2 用完整块：R8 续块一旦在 v2 合并回去，a_text 与 a_segs 行映射会错位；
        # 长答案按原块落一条题，span 仍精确覆盖原文。
        return {"blocks": blocks, "leftovers": leftovers, "dropped_qnos": dropped,
                "head_drops": head_drops,
                "unrecognized_numbered": unrecognized_numbered,
                "qlist_mode": strategy.is_qlist}

    # ---- R8 超长块续切 ----
    out: List[dict] = []
    for b in blocks:
        if _tokens(b["q_text"] + b["a_text"]) <= MAX_TOKENS or not b["a_text"]:
            out.append(b)
            continue
        head_end = (b["a_segs"][0][0] if b.get("a_segs")
                    else b["source_span"][0] + head_len_of(md_text, b["source_span"][0]))
        parts = _paras_with_spans(b["a_text"], head_end, b.get("a_segs"), md_text)
        runs, acc, acc_tok, run_start = [], "", 0, None
        for ptext, (ps, pe) in parts:
            pt = _tokens(ptext)
            if acc and acc_tok + pt > MAX_TOKENS:
                runs.append((acc, [run_start, ps]))
                acc, acc_tok, run_start = "", 0, None
            if not acc:
                run_start = ps
            acc += ptext
            acc_tok += pt
        if acc:
            last_end = (b["a_segs"][-1][1] if b.get("a_segs") else b["source_span"][1])
            while last_end > run_start and md_text[last_end - 1] == "\n":
                last_end -= 1
            runs.append((acc, [run_start, last_end]))
        for j, (atext, span) in enumerate(runs):
            nb = dict(b)
            nb.pop("a_segs", None)      # a_text 已被再切，行级映射失效 → 走旧口径（R8 块仅用于续并）
            if j == 0:
                nb["a_text"], nb["source_span"] = atext, [b["source_span"][0], span[1]]
            else:
                nb["q_text"], nb["a_text"] = "", atext
                nb["style"] = b["style"] + "/续"
                nb["source_span"] = list(span)
            out.append(nb)
    return {"blocks": out, "leftovers": leftovers, "dropped_qnos": dropped,
            "head_drops": head_drops,
            "unrecognized_numbered": unrecognized_numbered,
            "qlist_mode": strategy.is_qlist}


def head_len_of(md_text: str, start: int) -> int:
    """块首行（题目行）长度。"""
    nl = md_text.find("\n", start)
    return (nl - start + 1) if nl != -1 else (len(md_text) - start)


def _seg_offset_map(a_text: str, segs, md_text: str):
    """`a_text` 偏移 → 原文偏移的阶梯表；对不上返回 None。

    答案区剔除页码/水印后 `a_text` 在原文里**不连续**（L1），此时"起始偏移 + 段落内
    累加"会随剔除量左漂。`a_segs` 给了每行在原文里的真实位置，按行拼一遍能还原
    精确映射；`a_text` 与拼出来的行文本不一致（被 `_reclaim_stem_continuation`
    裁过）就放弃，由调用方退回旧口径。
    """
    pieces = [md_text[s:e] for s, e in segs]
    if "".join(pieces).rstrip("\n") != a_text:
        return None
    a_starts, o_starts, off = [], [], 0
    for (s, _e), piece in zip(segs, pieces):
        a_starts.append(off)
        o_starts.append(s)
        off += len(piece)
    return a_starts, o_starts


def _orig_at(mapping, x: int) -> int:
    """把 `a_text` 偏移换成原文偏移（落在某一行内则按行内相对位置平移）。"""
    a_starts, o_starts = mapping
    i = max(0, bisect.bisect_right(a_starts, x) - 1)
    return o_starts[i] + (x - a_starts[i])


def _paras_with_spans(a_text: str, base: int, segs=None, md_text: Optional[str] = None):
    """a_text 按空行切段 → [(段文本, [s,e])]，span 相对原文。

    给了 `segs` + `md_text` 就按行映射算偏移（答案区有空洞也准，见 L1）；
    映射对不上或没给，退回 `base` 累加的旧口径。
    """
    mapping = _seg_offset_map(a_text, segs, md_text) if (segs and md_text is not None) else None
    parts, pos = [], 0
    for m in re.finditer(r'\n[ \t]*\n', a_text):
        seg = ((_orig_at(mapping, pos), _orig_at(mapping, m.end()))
               if mapping else (base + pos, base + m.end()))
        parts.append((a_text[pos:m.end()], seg))
        pos = m.end()
    seg = ((_orig_at(mapping, pos), _orig_at(mapping, len(a_text)))
           if mapping else (base + pos, base + len(a_text)))
    parts.append((a_text[pos:], seg))
    return parts


# ============================ chunk_v2 ============================

_QTYPE_RULES = [
    ("HR", re.compile(r'自我介绍|介绍(一下|下)?自己|(?:你|您|自己|自身|个人)的?优缺点|职业规划|离职|薪资|加班|反问|为什么选择|团队合作|抗压|兴趣爱好|最大的收获|性格')),
    ("算法", re.compile(r'算法|复杂度|链表|二叉|动态规划|排序|手写|手撕|[Ll]eet[Cc]ode|数组|栈和队列|拓扑')),
    ("项目", re.compile(r'(?:你|您|自己|简历)的?项目|项目(?:经验|经历|亮点|难点|介绍|负责)|简历|你负责|遇到的难点|架构演进|上线流程')),
    ("场景", re.compile(r'如何设计|怎么设计|设计一个|设计一套|线上|生产环境|排查|宕机|秒杀|高并发|怎么办|突发|限流')),
]
_QTYPE_DEFAULT = "八股"
# 对外口径（评审 M2）：`八股` 是抽取的默认值，不构成"人工/模型治理过"的证据；
# extract / remap_state 判治理与继承时都必须认这一个常量，别再各写一遍字面量。
QTYPE_DEFAULT = _QTYPE_DEFAULT


def classify_qtype(q_text: str) -> str:
    for t, rx in _QTYPE_RULES:
        if rx.search(q_text):
            return t
    return _QTYPE_DEFAULT


def _conf_of(style: str, q_text: str) -> str:
    if style in ("题号", "问句"):
        return "high"
    return "high" if _is_qline(q_text) else "low"


# 选择题选项行：行首是**独立**的 A-F 标记（其后不接 ASCII 字母/数字），可带
# 、.．)）:： 分隔。必须带这个"不接字母数字"的断言，否则 ArrayList / BIO / AQS /
# CMS收集器 / Collection… 这类术语行会被当成选项行（2026-12-06 实测假阳性 81%）。
RE_OPTION_LINE = re.compile(r'^\s*([A-F])(?![A-Za-z0-9])\s*[、.．)）:：]?\s*\S')
# 单行内多个选项标记（"A 冒泡 B 快排 C 归并 D 堆排"）。
RE_OPTION_INLINE = re.compile(r'(?:^|\s)([A-F])(?![A-Za-z0-9])\s*[、.．)）:：]?\s+\S')


def _looks_option_answer(a: str) -> bool:
    """a 是不是选择题选项块（A/B/C/D），而不是目录幽灵答案。

    判据：≥2 个非空行全部是选项行且标记字母严格递增；或单行内含 ≥2 个选项标记。
    """
    lines = [x.strip() for x in (a or "").splitlines() if x.strip()]
    if not lines:
        return False
    letters = []
    for x in lines:
        if len(RE_OPTION_INLINE.findall(x)) >= 2:
            return True
        m = RE_OPTION_LINE.match(x)
        if not m:
            return False
        letters.append(m.group(1))
    return len(letters) >= 2 and all(p < q for p, q in zip(letters, letters[1:]))


def _toc_ghost_answer(a: str) -> bool:
    """目录幽灵答案：1-6 个短行、全无句读标点（F2，评审评论2）。

    形态来自目录条目的邻行（“运⾏时常量池\\n直接内存”），不是真答案。
    同题干去重时幽灵让位给实质答案，兜住 TOC 掩码逃逸的条目。

    选择题选项块（"A 正向最大匹配法 / B 逆向最大匹配法 / …"）恰好也满足"短行 + 无句读"，
    曾被误判成幽灵答案，去重时把**带选项的那条题**丢掉、只留零长 span 的空答案副本
    （849e1430 / e06807c2 实测）。选项块一律不算幽灵。
    """
    if _looks_option_answer(a):
        return False
    lines = [x.strip() for x in a.splitlines() if x.strip()]
    if not 1 <= len(lines) <= 6:
        return False
    return all(len(x) <= 24 and not re.search(r"[。！？!?；;：:]", x)
               for x in lines)


def _body_after_stem(seg: str, consumed: int, tail: str = "") -> str:
    """剥掉拆除题干实际消耗的前 consumed 个非空行，并把同行摘下的答案尾巴放回开头。"""
    lines = seg.splitlines(keepends=True)
    seen = 0
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        seen += 1
        if seen == consumed:
            body = "".join(lines[i + 1:])
            if tail:
                if ln.endswith("\r\n"):
                    ending = "\r\n"
                elif ln.endswith("\n"):
                    ending = "\n"
                elif ln.endswith("\r"):
                    ending = "\r"
                else:
                    ending = ""
                body = tail + ending + body
            return body
    return seg


def _split_answers(a_text: str, a_base: int, a_segs: list | None = None):
    """v2 后置切分：a_text 内"空行前置的独立问句/考点行"另起新题（R2' 守卫）。

    a_segs = 该块每行在原文里的 (start, end)（chunk() 落库，行序为剔除噪声前的原始行序）。
    给了 a_segs 就按行映射 span（精确）；没给则退化为 a_text 累计偏移的旧口径
    （a_text 剔过页码/目录行，累计长度会整体前移，仅作兼容兜底）。
    返回 (head_a_text, new_items)；new_items 的 q 为原文行文本。
    """
    lines = a_text.splitlines(keepends=True)
    starts, pos = [], 0
    for ln in lines:
        starts.append(pos); pos += len(ln)
    starts.append(pos)
    segs: list[tuple[list[int], int, int]] = []
    prev_blank, in_code, cur = True, False, []

    def flush(end_rel: int) -> None:
        if cur:
            segs.append((list(cur), starts[cur[0]], end_rel))

    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("```"):
            in_code = not in_code
            cur.append(i); continue
        if in_code:
            cur.append(i); continue
        inner = strip_bold(s)      # v2 增强：粗体问句行与普通问句行同口径判定
        if (0 < len(inner) <= 120 and not RE_LIST_ITEM.match(inner)
                and not RE_DECIMAL.match(inner)
                and not inner.rstrip().endswith(("：", ":"))
                and not _is_codeish(inner)
                and not _is_wrapped_tail(inner)
                and _qnorm_len(inner) >= 6
                and ((prev_blank and (RE_KPOINT.match(inner) or _is_qline(inner)))
                     or _is_strong_qline(inner))):
            flush(starts[i])
            cur = [i]
        else:
            cur.append(i)
        prev_blank = not s
    flush(len(a_text))
    if not segs:
        return a_text, []
    out = [a_text[s:e] for _idx, s, e in segs]
    head = out[0]
    new_items = []
    for (idxs, s, e), seg in zip(segs[1:], out[1:]):
        seg_lines = [x.strip() for x in seg.splitlines() if x.strip()]
        first_line = strip_bold(seg_lines[0])   # 题干剥粗体壳
        consumed = 1
        # D1：答案区内拆出的题同样做换行续接（与主通道同口径）
        if len(seg_lines) > 1 and _is_stem_continuation(first_line, seg_lines[1]):
            first_line = _join_stem(first_line, strip_bold(seg_lines[1]))
            consumed = 2
        # 一行里“问句 + 紧跟的答案引导”只取问句部分作题干（与主通道同一函数）。
        first_line, tail = _trim_question_text(first_line)
        m = RE_KPOINT.match(first_line)
        new_items.append({"q": (m.group(1) if m else first_line)[:200],
                          "a": _body_after_stem(seg, consumed, tail),
                          "style": "考点" if m else "问句", "_idxs": idxs})
    for it in new_items:
        idxs = it.pop("_idxs")
        if a_segs and idxs[-1] < len(a_segs):
            it["span"] = [a_segs[idxs[0]][0], a_segs[idxs[-1]][1]]
        else:
            it["span"] = [a_base + starts[idxs[0]], a_base + starts[idxs[-1] + 1]]
    return head, new_items


def _merge_intervals(spans: List[Sequence[int]]) -> List[Tuple[int, int]]:
    """区间并集（相邻/重叠合并），用于 coverage 不重复计数。"""
    out: List[Tuple[int, int]] = []
    for s, e in sorted((int(s), int(e)) for s, e in spans if e > s):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _span_len(spans: List[Sequence[int]]) -> int:
    return sum(e - s for s, e in _merge_intervals(spans))


def _overlap_len(a: List[Sequence[int]], b: List[Sequence[int]]) -> int:
    """两个区间集的交集总长。"""
    aa, bb = _merge_intervals(a), _merge_intervals(b)
    i = j = total = 0
    while i < len(aa) and j < len(bb):
        lo, hi = max(aa[i][0], bb[j][0]), min(aa[i][1], bb[j][1])
        if lo < hi:
            total += hi - lo
        if aa[i][1] < bb[j][1]:
            i += 1
        else:
            j += 1
    return total


# 成对围栏与未闭合围栏（只开不关，OCR/docx 常见）都作为代码段原样保留。
_RE_FENCE_SPLIT = re.compile(r'(```.*?(?:```|$)|~~~.*?(?:~~~|$))', re.S)
_RE_SEPARATOR_LINE = re.compile(r'^[ \t]*(?:-{5,}|\*{3,}|_{3,})[ \t]*$', re.M)
_RE_BLANK_RUN = re.compile(r'\n[ \t]*\n(?:[ \t]*\n)+')


def _clean_answer_text(a: str) -> str:
    """输出展示层清洗（docs/40 §8.5）：删整行分割线、折叠 3+ 连续换行为单个空行。

    围栏代码块（``` / ~~~）内部原样保留，不删分割线、不折叠空行（§8.6 代码
    保留原行）。只改 item['a'] 展示文本；source_span 与原文不丢字（判据⑥）
    保持不动，不影响回溯与覆盖统计。
    """
    if not a:
        return a
    parts = _RE_FENCE_SPLIT.split(a)
    for i in range(0, len(parts), 2):     # 奇数下标是完整围栏段，跳过
        seg = parts[i]
        seg = _RE_SEPARATOR_LINE.sub('', seg)
        seg = _RE_BLANK_RUN.sub('\n\n', seg)
        parts[i] = seg
    return ''.join(parts)


# 消融开关（chunk_diag ablate「同题去重」）：恒为 True，仅供诊断临时关闭去重，
# 生产路径不受影响。放在模块级是为了能用 setattr 做单规则消融，不改动去重实现。
_DEDUP_ENABLED = True


def _line_starts(md_text: str) -> List[int]:
    """每行起始偏移 + 末尾哨兵，供"偏移 → 行号"反查。"""
    starts, pos = [], 0
    for ln in md_text.splitlines(keepends=True):
        starts.append(pos)
        pos += len(ln)
    starts.append(pos)
    return starts


def _deduct_suspect(md_text: str, item_iv, deduct_iv) -> Dict[str, int]:
    """P2-1：扣除区盲区的显式计数（按行）。

    coverage 对"被水印/页码/目录规则扣掉的行"是盲的：这些行既不进 item，又从分母里
    剔除，所以误吞正文时 coverage 不降、leftovers 也不涨（leftovers 只统计
    `why=未识别正文`）。这里把最可疑的两类扣除行数出来：

    - `inside_items`：落在某个 item span 内部（与既有 `noise_in_items` 同源，但按行计）
    - `adjacent_items`：不落在 item 内，但紧邻 item 边界（前后 2 行内）——最可能是
      上一题答案尾部或下一题题干被当成水印/页码吞掉

    只计数、不改切题结果：items / coverage / leftovers 全部保持原样。
    """
    starts = _line_starts(md_text)
    if len(starts) < 2:
        return {"inside_items": 0, "adjacent_items": 0}

    def li(off: int) -> int:
        i = bisect.bisect_right(starts, max(0, off)) - 1
        return max(0, min(i, len(starts) - 2))

    inside: set = set()
    adjacent: set = set()
    for s, e in item_iv:
        a, b = li(s), li(max(s, e - 1))
        inside.update(range(a, b + 1))
        adjacent.update(range(a - 2, a))
        adjacent.update(range(b + 1, b + 3))
    adjacent -= inside
    n_in = n_adj = 0
    for s, e in deduct_iv:
        for i in range(li(s), li(max(s, e - 1)) + 1):
            if i in inside:
                n_in += 1
            elif i in adjacent:
                n_adj += 1
    return {"inside_items": n_in, "adjacent_items": n_adj}


def chunk_v2(md_text: str) -> Dict:
    """切题器 v2：items/probe/coverage/note/leftovers/dropped_qnos（判据见模块 docstring）。"""
    res = chunk(md_text, split_long=False)
    # 整篇题单（`- ` 列表题 / `1：` 冒号编号）的题干常带 `->`/`+` 等示例符号（如链表题），
    # D2 代码碎片终检会误杀，题单模式下跳过该终检（其余文档口径不变）。
    # 门控结果由 chunk() 一次算出（它看到的是行内层级拆分后的行），此处不再用另一套行集重判。
    qlist_mode = bool(res.get("qlist_mode"))
    items: List[dict] = []
    seq = [0]

    def add(q, a, span, style):
        seq[0] += 1
        items.append({"seq": seq[0], "q": q, "a": _clean_answer_text(a), "span": list(span),
                      "qtype": classify_qtype(q), "conf": _conf_of(style, q)})

    for b in res["blocks"]:
        # 注：R8 续块（style 端 "/续"）仅 split_long=True 时产生，v2 恒 False，无并回分支。
        a_rest, extra = _split_answers(b["a_text"], b["source_span"][0], b.get("a_segs"))
        end = extra[0]["span"][0] if extra else b["source_span"][1]
        add(b["q_text"], a_rest, [b["source_span"][0], end], b["style"])
        for e in extra:
            add(e["q"], e["a"], e["span"], e["style"])

    # D2 出口终检：漏过行级判定的代码碎片不产题（docx 无围栏形态）。
    # 内容并入上一题答案、span 顺延保持可回溯；无上题时降为 probe 候选。
    # 不在行分类层拦编号代码行：那会吃掉 qid 递进链，误伤其后的真题。
    cleaned: List[dict] = []
    frag_probe: List[dict] = []
    for it in items:
        if not qlist_mode and is_code_fragment(it["q"]):
            if cleaned:
                prev = cleaned[-1]
                prev["a"] = (prev["a"] + "\n" + it["q"] + "\n" + it["a"]).strip("\n")
                prev["span"][1] = it["span"][1]
            else:
                frag_probe.append({"span": it["span"], "why": "代码碎片"})
            continue
        cleaned.append(it)
    items = cleaned

    # T39（docs/61）：目录行漏网的全角页码尾巴在出口统一去掉。同一题带/不带页码会被
    # 当成两道题（`简述…含义１１０` 与正文的 `简述…含义`），去尾后由下面的去重收敛。
    # 只在剩余题干仍够长时去，避免把以数字结尾的真题干截断成碎片。
    for it in items:
        q2 = RE_TOC_PAGE_TAIL.sub("", it["q"]).strip()
        if q2 != it["q"] and len(q2) >= 6:
            it["q"] = q2

    # 同一文档内完全重复的题干（网页标题与正文题号重复）只做保守合并：
    # 空答案 / 极短答案被更完整答案替换；两条都有实质答案时都保留，
    # 避免不同章节下的同题异答被吞掉。
    dedup: Dict[str, dict] = {}
    dedup_pos: Dict[str, int] = {}   # key → items_after 中的位置（替代 O(n²) 的 .index）
    items_after: List[dict] = []
    # F1-4：去重丢弃的 item 记进诊断字段。以前被 `continue` 丢掉的 item 既不进 items
    # 也不进 leftovers，内容静默消失、coverage 与 note 都看不见（实测 27 个选择题选项块
    # 处于"既无 item 也无 leftover"状态）。只记诊断，不塞 leftovers，避免扰动扣除口径。
    dedup_dropped: List[dict] = []

    def _drop(it: dict, why: str) -> None:
        dedup_dropped.append({"span": list(it["span"]), "q": it["q"], "why": why})

    for it in items:
        if not _DEDUP_ENABLED:          # 消融：关掉同题去重（chunk_diag ablate）
            items_after.append(it)
            continue
        key = re.sub(r'\s+', '', it["q"]).lower()
        if key not in dedup:
            dedup[key] = it
            dedup_pos[key] = len(items_after)
            items_after.append(it)
            continue
        old = dedup[key]
        # F2（评审评论2）：幽灵答案（目录邻行垃圾）让位给实质答案，
        # 必须先于空答案规则，否则“空答案被幽灵替换”会复活幽灵。
        old_ghost = _toc_ghost_answer(old["a"])
        new_ghost = _toc_ghost_answer(it["a"])
        if old_ghost and not new_ghost:
            items_after[dedup_pos[key]] = it
            dedup[key] = it
            _drop(old, "幽灵答案让位")
        elif new_ghost and not old_ghost:
            _drop(it, "被判幽灵答案")
            continue
        elif not old["a"].strip() and it["a"].strip():
            items_after[dedup_pos[key]] = it
            dedup[key] = it
            _drop(old, "空答案被替换")
        elif old["a"].strip() and not it["a"].strip():
            _drop(it, "空答案副本")
            continue
        elif old["a"].strip() and it["a"].strip():
            # 两条都有实质答案：若一条是另一条的前缀/子串（目录摘要 vs 正文答案），
            # 保留更长的一条；否则都保留，交给后续 q_norm 去重/人工复核。
            old_n = re.sub(r'\s+', '', old["a"]).lower()
            new_n = re.sub(r'\s+', '', it["a"]).lower()
            if old_n and new_n and (old_n in new_n or new_n in old_n):
                if len(new_n) > len(old_n):
                    items_after[dedup_pos[key]] = it
                    dedup[key] = it
                    _drop(old, "短答案被长答案替换")
                else:
                    # 2026-12-10 评审 M1：新答案不长于旧答案时，旧实现既不 append 也不
                    # _drop —— item 静默消失（不进 items / dedup_dropped / coverage）。
                    # 只补诊断，不改切题结果（回归基线不受影响）。
                    _drop(it, "新答案不长于旧答案，保留旧答案")
            else:
                items_after.append(it)
        else:
            _drop(it, "双空去重")
            continue
    items = items_after

    # F1-3：零长 span 的 item 不产题（重复 bound 的残留兜底）。只进诊断字段。
    degenerate_spans: List[dict] = []
    _kept: List[dict] = []
    for it in items:
        if it["span"][0] >= it["span"][1]:
            degenerate_spans.append({"span": list(it["span"]), "q": it["q"]})
        else:
            _kept.append(it)
    items = _kept

    # F2-2：题干折行尾巴回接——只作用于 v2 出口，不改 chunk() 的 blocks 语义。
    # 答案极短（≤25 字）且 `_is_stem_continuation` 认定它是悬空题干的换行续段时，
    # 这段文本属于题干而不是答案（实测 17 条 / 15 篇）。span 不变（已覆盖该区域）。
    for it in items:
        a = (it["a"] or "").strip()
        if a and len(a) <= 25 and _is_stem_continuation(it["q"], a):
            it["q"] = _join_stem(it["q"], a)
            it["a"] = ""
            it["qtype"] = classify_qtype(it["q"])

    # probe：孤立代码区始终暴露；items 为空时再给 1–3 个候选区块
    probe = []
    for l in res["leftovers"]:
        if l["why"] == "块前代码" and l["span"][1] - l["span"][0] >= 80:
            region_lines = [x.strip() for x in md_text[l["span"][0]:l["span"][1]].splitlines() if x.strip()]
            # 整段都是编号代码行（docx/OCR 无围栏形态）→ 代码碎片，而非一般孤立代码区。
            numbered_code = bool(region_lines) and all(
                re.match(r'^\d{1,3}\s*[.、．)）]', x) and _is_codeish(x) for x in region_lines)
            probe.append({"span": l["span"], "why": "代码碎片" if numbered_code else "孤立代码区"})
            if len(probe) >= 3:
                break
    if not items:
        probe.extend(frag_probe[:max(0, 3 - len(probe))])
    if not items and len(probe) < 3:
        lines = md_text.splitlines(keepends=True)
        starts, pos = [], 0
        for ln in lines:
            starts.append(pos); pos += len(ln)
        starts.append(pos)
        in_code = False
        for i, ln in enumerate(lines):
            s = ln.strip()
            if s.startswith("```"):
                in_code = not in_code; continue
            if in_code or _is_toc_line(s) or RE_PAGE.match(s) or not s:
                continue
            if (_match_question(ln) or RE_KPOINT.match(s)
                    or ((RE_QEND.search(s) or RE_INTERROGATIVE.search(s)) and len(s) <= 160)):
                why = ("代码碎片" if _is_codeish(s) else
                       "题号行" if _match_question(ln) else
                       "考点行" if RE_KPOINT.match(s) else "问句行")
                probe.append({"span": [starts[i], starts[i + 1]], "why": why})
                if len(probe) >= 3:
                    break

    # coverage：净覆盖 / 可计入总长
    # 2026-11-19 审核修复：扣除区（页码/目录/水印）常常落在 item span 内部，旧口径
    # "covered 累加 + 分母减扣除"两边同时计，会算出 >1.0 的 coverage（实测 1.0612）。
    total = len(md_text)
    item_iv = [it["span"] for it in items]
    deduct_iv: List[Sequence[int]] = []
    deduct_detail: Dict[str, int] = {}
    for l in res["leftovers"]:
        if l["why"] == "未识别正文":
            continue
        s, e = l["span"]
        deduct_iv.append((s, e))
        deduct_detail[l["why"]] = deduct_detail.get(l["why"], 0) + (e - s)
    covered = _span_len(item_iv)
    noise_in_items = _overlap_len(item_iv, deduct_iv)
    suspect = _deduct_suspect(md_text, item_iv, deduct_iv)
    # 疑似漏题（评审 #3）：两类「未成题」的题号行——①未识别正文里含题号特征的行；
    # ②chunk() 诊断的跳号无问号未成题行（dropped_qnos，bleed 进上一题答案区，
    # 不产生 leftover）。与 item span 重叠的部分从净覆盖中扣回，note 单列报警；
    # 无题号特征的内容不受影响。
    missed_iv = [(l["span"][0], l["span"][1]) for l in res["leftovers"]
                 if l["why"] == "未识别正文"
                 and any(_match_question(ln)
                         for ln in md_text[l["span"][0]:l["span"][1]].splitlines())]
    missed_iv += [tuple(sp) for sp in res.get("dropped_qnos", [])]
    missed = _overlap_len(item_iv, missed_iv)
    deduct = _span_len(deduct_iv)
    net = covered - noise_in_items - missed
    denom = max(1, total - deduct)
    coverage = round(min(1.0, max(0.0, net / denom)), 4) if total else 1.0
    note = "扣除:" + (", ".join(f"{k} {v}" for k, v in sorted(deduct_detail.items())) or "无") \
           + f"; 总长 {total}, 覆盖 {covered}(其中噪声 {noise_in_items}), 净覆盖 {net}, 扣除 {deduct}"
    if missed_iv:
        note += f"; 疑似漏题 {len(missed_iv)} 处 {missed} 字"
    if suspect["inside_items"] or suspect["adjacent_items"]:
        note += (f"; 扣除区可疑行 内部 {suspect['inside_items']} / "
                 f"紧邻 {suspect['adjacent_items']}")
    for it in items:                       # 兜底：续块/碎片合并与去重也可能拼回噪声
        # 换行归一只放这里（2026-12-05）：生产语料 100% CRLF，行尾 \r 会让整行锚点失配
        # （`-----\r` 删不掉、多空行折不掉）。前面 add() 里的清洗保持原样，去重判据
        # 仍读原始文本，题数不受影响；这里只决定最终展示文本。
        it["a"] = _clean_answer_text(it["a"].replace("\r\n", "\n").replace("\r", "\n"))
    # R6-29：把 v2 内部的 leftovers/dropped_qnos 一并透出——评测侧（eval_cluster
    # md_stats）需要按 v2 口径重算 micro-coverage 与未识别正文，不再借 v1 chunk() 形状。
    head_drops = res.get("head_drops") or []
    if head_drops:                          # 答案丢失告警：coverage 之外的独立计数
        by_why = Counter(w for w, _ in head_drops)
        note += "; 题干后首行被扣除 " + ", ".join(f"{k} {v}" for k, v in sorted(by_why.items()))
    # F1-4 / F1-3 / 类3 方向 A：三项诊断只计数、不改切题结果，也不进 leftovers。
    unrec = res.get("unrecognized_numbered") or []
    unrec_chars = sum(e - s for s, e in unrec)
    if dedup_dropped:
        note += f"; 去重丢弃 {len(dedup_dropped)} 条"
    if degenerate_spans:
        note += f"; 零长span不产题 {len(degenerate_spans)} 条"
    if unrec:
        note += f"; 编号行未成题 {len(unrec)} 行 {unrec_chars} 字"
    return {"items": items, "probe": probe, "coverage": coverage, "note": note,
            "qlist_mode": qlist_mode,
            # 评审 T66：疑似漏题给结构化字段——chunk_diag 原先从 note 文案里正则回捞，
            # 文案一改指标就静默变 0。note 文案保持原样不动。
            "missed": len(missed_iv), "missed_chars": missed,
            # 2026-12-14：把疑似漏题的位置也透出。`missed` 只是计数，用它做"要不要修"的判断
            # 会误判——实测 125 处里 121 处是章节小标题/答案正文（形态误报），只有 4 处是真漏。
            # 这里给 span，评测侧才能按形态分桶（chunk_diag.missed_shapes）。
            "missed_spans": [[s, e] for s, e in missed_iv],
            "leftovers": res["leftovers"], "dropped_qnos": res.get("dropped_qnos", []),
            "answer_head_dropped": len(head_drops),
            "deduct_suspect": suspect,
            "dedup_dropped": dedup_dropped,
            "degenerate_spans": degenerate_spans,
            "unrecognized_numbered": {"lines": len(unrec), "chars": unrec_chars}}


def _summary(q: str) -> str:
    s = re.sub(r'\s+', '', q)
    return s[:12] if s else "(无题干)"


def render(md_text: str) -> str:
    """两步输出：第一步纯文本清单，第二步 JSON。"""
    import json as _json
    v2 = chunk_v2(md_text)
    lines = ["第一步：题目清单"]
    if v2["items"]:
        lines += [f"{it['seq']}. {_summary(it['q'])}" for it in v2["items"]]
    else:
        lines.append("无")
    v2_out = {k: v for k, v in v2.items() if k != "note"}
    lines += ["", "第二步：", _json.dumps(v2_out, ensure_ascii=False, indent=1),
              "", v2["note"]]
    return "\n".join(lines)


def main(argv=None) -> int:
    import argparse
    import json as _json
    ap = argparse.ArgumentParser(description="面经切题器（v2 两步输出）")
    ap.add_argument("file", nargs="?", help="输入 md/txt 文件；缺省读 stdin")
    ap.add_argument("--v1", action="store_true", help="输出 v1 blocks/leftovers schema")
    args = ap.parse_args(argv)
    import sys as _sys
    if args.file:
        # 评审 T90：这里原来自带第三份解码顺序。三份副本迟早会分叉（改一处漏两处），
        # 解码口径只有 `kb/textio` 那一处（gate / extract 已走它）。局部导入避免
        # chunker 顶部引入包依赖——chunk() 本身仍是"仅 stdlib 的纯函数"。
        from mianjing_kb.kb.textio import read_text_info
        text, _enc = read_text_info(Path(args.file))
    else:
        text = _sys.stdin.read()
    if args.v1:
        res_v1 = chunk(text)
        for b in res_v1["blocks"]:
            b.pop("a_segs", None)       # 行级偏移是内部口径，不进 CLI 输出
        print(_json.dumps(res_v1, ensure_ascii=False, indent=1))
    else:
        print(render(text))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
