# -*- coding: utf-8 -*-
"""确定性题目质量预检规则。

只隔离高置信代码/注释片段及明确的区段残片、答案错配、多题混杂；不按长度或
“是否含问号”这类弱信号判题。自然语言中的代码题（如“解释 ++i 和 i++ 的区别？”）
必须保留。

与 2026-11-20 附件包版本的差异（复核修复）：
- 提问/指令语义只在**行首**生效，避免代码注释里的“输出/说明/请求”把代码行
  放回题目队列；
- 声明式代码必须带代码标点（; = , [ ] ( ) { }）才判代码，避免把
  “int 类型占几个字节”这类正常面试题误杀；
- 容忍审核 CSV 为防公式注入加的行首单引号，规则回放不会因导出格式漏检。
"""
from __future__ import annotations

import re

_CJK = re.compile(r"[\u4e00-\u9fff]")
_ASK_HEAD = re.compile(
    r"^(?:请|解释|分析|说明|描述|谈谈|介绍|说说|写出|实现|计算|求|比较|遍历|"
    r"什么是|什么叫|如何|为什么|区别|是否|哪一个|哪种|选择|输出)"
)
_QUESTION_END = re.compile(r"[?？]\s*$")
_CODE_PATTERNS = (
    ("preprocessor", re.compile(r"^\s*#\s*(?:include|define|if|ifdef|ifndef|endif|pragma)\b", re.I)),
    ("comment", re.compile(r"^\s*/\s*\*.*(?:\*/|$)|^\s*//")),
    ("return", re.compile(r"^\s*(?:return\s+|返回\s*)[^。！？?]+\s*;?\s*$", re.I)),
    ("control", re.compile(r"^\s*(?:if|else\s+if|while|for|switch|catch)\s*\(.*$", re.I)),
    ("increment", re.compile(r"^\s*(?:\+\+|--)\s*[\w\u4e00-\u9fff]+\s*;?\s*$")),
    ("increment_list", re.compile(
        r"^\s*(?:\+\+|--)\s*[A-Za-z_]\w*\s*,\s*(?:\+\+|--)\s*[A-Za-z_]\w*\s*\)?\s*;?\s*$"
    )),
    ("condition", re.compile(
        r"^\s*[A-Za-z_]\w*(?:\s*\[[^]]+\])?\s*(?:==|!=|<=|>=|<|>)\s*"
        r"[^！？?]+[;)]?\s*$"
    )),
    ("declaration", re.compile(
        r"^\s*(?:(?:const|static|unsigned|signed|long|short|int|char|float|double|void|size_t|bool|struct|enum)\s+)"
        r"(?:\*\s*)?[A-Za-z_\u4e00-\u9fff]\w*(?:\s*\[[^]]*\])?\s*(?:\([^;]*\))?\s*(?:=\s*[^;]+)?\s*[;,]?\s*$"
    )),
    ("assignment", re.compile(
        r"^\s*[A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff]*(?:\s*\[[^]]+\])?\s*"
        r"(?:=|\+=|-=|\*=|/=)\s*[^。！？?]+[;,]?\s*$"
    )),
    ("call", re.compile(r"^\s*[A-Za-z_]\w*\s*\([^！？?]*$")),
)


def _strip_numbering(text: str) -> str:
    s = re.sub(r"^\s*(?:\d{1,3}\s*[.、．)）]|[（(]\d{1,3}[)）])\s*", "", text)
    return s.strip().strip("`' ")


def code_fragment_reason(text: str | None) -> str | None:
    """返回高置信代码片段原因；自然语言问题返回 None。

    提问词只在行首判定：`// 输出格式说明`、`return 输出结果;` 仍是代码，
    而 `分析以下代码输出什么？`、`解释 return 0 的作用` 仍保留为题目。
    """
    s = _strip_numbering(str(text or "").strip())
    if not s:
        return None
    if _QUESTION_END.search(s) or _ASK_HEAD.search(s):
        return None
    for reason, pattern in _CODE_PATTERNS:
        if not pattern.match(s):
            continue
        # “int 类型占几个字节 / long 占几个字节”是典型面试题，不是声明行。
        # 只含中文自然语言、没有任何代码标点的声明式行不按代码处理。
        if reason == "declaration" and _CJK.search(s) and not re.search(r"[;=,\[\](){}]", s):
            continue
        # 自然语言题里引用方法名（`run() 和 start() 区别`、`wait()方法...`）不是代码行。
        if (reason == "call" and _CJK.search(s)
                and re.search(r"\)[^()]*[\u4e00-\u9fff]", s)
                and "//" not in s and "/*" not in s
                and not re.search(r"[;{}\"']", s)):
            continue
        return reason
    # OCR 后的中文代码返回语句 / C/C++ 常见指针及数组表达式。
    if re.match(r"^\s*(?:结果|[A-Za-z_]\w*)\s*\[[^]]+\]\s*=.+;\s*$", s):
        return "assignment"
    return None


def manual_review_flags(flags: list[str] | tuple[str, ...] | set[str] | None) -> set[str]:
    """需要人工确认、不得只凭 LLM reviewer 放行的质量标记。"""
    return set(flags or ()) & {"残缺", "代码片段", "答案错配", "多题混杂"}


# ---------------- 题干碎片（2026-12-15，补答前置筛） ----------------
# 背景：空答案补答实跑后抽查发现，题干本身不成立的题（XML 标签残片、"的和生长环境）?"、
# "…因为 "这种从中间切开的半句）补出来的答案没有检索意义，模型有时正确拒答、有时硬答。
# 这里只收**强信号**：切题器从中间断开留下的形态痕迹，不按"短""没问号"这类弱信号判
# （`数据倾斜。` 这种短语不是碎片，照样可以补答）。
_UNIT_START = re.compile(r"^\s*[,，、。；;：:）)】\]》>…]")
# ". 如何保证…"：列表项符号与题号残留（`2020. 实现…` 这种编号已由 _strip_numbering 处理）
_DOT_START = re.compile(r"^\s*\.[\s\u4e00-\u9fff]")
_XML_ONLY = re.compile(r"^(?:<[^<>]{1,60}>)+$")
# 中文题干不会以这些虚词**单独**开头——出现即说明前面还有半句被切掉了。
# 刻意不含"就/都/也/还/了/则/其"："就你申请的这个职位…""了解哪些开源中间件?"
# "都是不同的…"都是正常题干，实测误杀过（补答池 196982 / 197211 / 216369）。
# 也不含"和/与"："与临时表的区别是什么？"是常见正常题干（省略主语的完整问句）。
_LEAD_PARTICLE = re.compile(r"^(?:的|而|并|或|被|把)")
# 悬空连词/连接标点结尾：句子没说完
_TAIL_DANGLING = re.compile(r"(?:[、，,：:]|因为|所以|但是|以及|或者|然后|并且|如果|由于)$")


def fragment_q_reason(text: str | None) -> str | None:
    """返回题干碎片原因；看起来是完整问题（或只是短语）返回 None。

    只判"切题从中间断开"的形态痕迹：纯 XML 标签、以标点/省略号开头、以虚词开头、
    以悬空连词结尾、右括号比左括号多（后半句被切走）。
    """
    s = _strip_numbering(str(text or "").strip())
    if not s:
        return "empty"
    if _XML_ONLY.match(s):
        return "xml_tag_only"
    # 标签占主体：去掉标签后几乎没剩字（`<url-pattern>/</url-pattern>` 这种）
    stripped = re.sub(r"<[^<>]{1,60}>", "", s).strip()
    if re.search(r"<[^<>]{1,60}>", s) and len(stripped) <= 2:
        return "xml_tag_only"
    if re.match(r"^</?[A-Za-z][\w.-]*\s*/?>$", s):
        return "xml_tag_only"
    # 带内容的配置片段：`<servlet-name>dispatcher</servlet-name>`、`<url-pattern>/app/*</url-pattern>`。
    # 真题目不会长这样；首版只判"纯标签"，这类漏了 5 条（216472/216478/216486 等）。
    if re.search(r"<[^<>]{1,80}>", s) and not _QUESTION_END.search(s) \
            and not re.search(r"什么|如何|为什么|怎么|哪些|区别|是否|能否|作用|原理", s):
        return "xml_tag_only"
    if _UNIT_START.match(s):
        return "leading_unit"
    if _DOT_START.match(s):
        return "leading_unit"
    if _LEAD_PARTICLE.match(s) and not re.match(r"^(?:是否|能否)", s):
        return "leading_particle"
    if s.count("）") + s.count(")") > s.count("（") + s.count("("):
        return "unbalanced_paren"
    if _TAIL_DANGLING.search(s) and not _QUESTION_END.search(s):
        return "dangling_tail"
    return None


def deterministic_quality_flags(q_text: str | None, a_text: str | None) -> set[str]:
    """识别可由文本结构确定的残缺/错配/多题信号。

    规则有意保守：不以短题干、空答案或长答案单独判无效；只检查明确的
    区段标题、题目包装说明、答案键、多道编号问题/追问和缺失代码上下文。
    """
    q = str(q_text or "").strip()
    a = str(a_text or "").strip()
    flags: set[str] = set()

    # 产品框架/答案提纲被单独切成题目：S028-S031 类。
    if re.match(r"^(?:根本|资源|ROI|需求)\s*[:：∶]", q, re.I):
        flags.add("残缺")
    if ("四个出发点" in q and all(x in q.lower() for x in ("需求", "根本", "资源"))
            and re.search(r"roi|roj", q, re.I)):
        flags.update(("残缺", "多题混杂"))
    # 访谈过程说明/答案式事实陈述不应被当作独立提问：S002/S004/S005 类。
    if re.match(r"^(?:假如|如果).{0,80}(?:他会问你|面试官会问)", q):
        flags.add("残缺")
    if re.match(r"^(?:get|post)\s+(?:传送的数据量|安全性)", q, re.I) and not re.search(r"[?？]|区别|为什么|如何", q):
        flags.add("残缺")
    # “如何解决：1.给出做法”本身是答案措施，不是被问到的问题：S033 类。
    if re.match(r"^如何解决\s*[:：]\s*(?:\d+[.、]|[-*])", q):
        flags.add("残缺")

    # 题目包装语/泛指选择题缺少真正问题或选项上下文：S057/S060 类。
    if re.match(r"^(?:大题|综合题).{0,30}(?:五道|几道|选\s*\d+|任选)", q):
        flags.add("多题混杂")
    if re.match(r"^(?:下面|下列)说法正确的是\s*[（(]?\s*[)）]?$", q) and a:
        flags.add("残缺")
    # 题干声称有程序/代码，但问题块与答案块都没有代码：无法可靠求输出/sizeof。
    if re.search(r"(?:如下|以下)程序|sizeof\s*\(\s*[A-Za-z_]", q, re.I) and not re.search(
            r"[{};]|#include|\b(?:int|char|struct|class|return)\b", q + "\n" + a, re.I):
        flags.add("残缺")
    if re.search(r"一段\s*(?:php|python|java|c\+\+?|c语言)?\s*代码.{0,20}(?:输出结果|运行结果)", q, re.I) and not a:
        flags.add("残缺")

    # 只有篇章标题/目录标题，不能充当答案：S019/S067 类。
    if a and len(a) <= 36 and re.match(
            r"^(?:[（(]?[一二三四五六七八九十0-9]+[)）]?\s*)?"
            r"[\u4e00-\u9fffA-Za-z0-9_、·-]{2,24}(?:篇|部分|笔试题|面经|题库)\s*[:：。．]?$", a):
        flags.add("答案错配")

    if a:
        # 参考答案串通常属于整页/整批选择题答案，不是单题答案：S059 类。
        answer_key_entries = re.findall(r"(?:^|[\s\r\n])\d{1,2}\s*[、.．)]\s*[A-DＡ-Ｄ]", a, re.I)
        if "参考答案" in a and len(answer_key_entries) >= 5:
            flags.add("多题混杂")

        # 答案字段中出现多道带明确问意的编号问题：S003/S066 类。
        numbered_question_heads = re.findall(
            r"(?m)^\s*\d{1,2}\s*[、.．)]\s*[^\r\n]{0,100}"
            r"(?:[?？]|什么|如何|为什么|区别|怎么|作用|原理|要求|写出|了解)", a)
        if len(numbered_question_heads) >= 2:
            flags.add("多题混杂")
        numbered_task_lines = re.findall(
            r"(?m)^\s*\d{1,2}\s*[、.．)]\s*[^\r\n]{0,120}"
            r"(?:题目|要求|代码|如何|了解|区别|怎么|什么|实现|输出)", a)
        if len(numbered_task_lines) >= 3:
            flags.add("多题混杂")

        # 面试对话/复盘里连续“又问/然后问”通常是多个题目的集合：S032 类。
        followups = re.findall(r"(?:然后他问|然后问|又问|接着问|还问|再问)", a)
        if len(followups) >= 3:
            flags.add("多题混杂")

        # 多个独立短行都像问题/任务，视为多题拼接，不作为单题答案：S034 类。
        task_lines = [line.strip() for line in a.splitlines() if line.strip() and len(line.strip()) <= 100
                      and re.search(r"(?:是什么|什么是|如何|怎么|实现一个|写一个|区别|原理|作用|[?？]$)", line)]
        if len(task_lines) >= 4:
            flags.add("多题混杂")

        # 答案明显属于另一个专题文章/群面记录：仅在题干是明确独立技术考点时触发。
        if re.search(r"数字证书|公钥|私钥", q) and re.search(r"群面面经|产品策划/运营", a):
            flags.add("答案错配")

    return flags

# ---------------- 答案重复题干修复（repair_answer_stem ↔ refresh.shrink_guard 共用） ----------------
STEM_SEPARATORS = "\n\r"
COLON_SEPARATORS = ":："
COLON_STEM_MIN_LEN = 8
_QUESTION_LIKE = re.compile(
    r"[?？]|^(?:什么是|什么叫|如何|为什么|怎么|怎样|哪些|哪个|是否|能不能|可不可以|"
    r"区别|介绍一下|介绍|说说|谈谈|解释|请)"
)


def answer_stem_repair(q_text: str | None, a_text: str | None) -> tuple[str, str] | None:
    """识别答案里的重复题干并剥离：返回 ("ghost", "") / ("prefix", rest) / None。

    换行/回车分隔总是重复题干；冒号分隔只在题干像问句或长度达到 `COLON_STEM_MIN_LEN`
    时剥离，避免把 `HashMap：是……` 这类短关键词题干后面紧跟的答案首词误删。
    """
    q = (q_text or "").strip()
    a = (a_text or "").strip()
    if not q or not a:
        return None
    if a == q:
        return "ghost", ""
    if not a.startswith(q):
        return None
    sep = a[len(q):len(q) + 1]
    if sep in STEM_SEPARATORS:
        rest = a[len(q):].lstrip(" \t\r\n:：")
        return ("prefix", rest) if rest.strip() else ("ghost", "")
    if sep in COLON_SEPARATORS:
        if len(q) < COLON_STEM_MIN_LEN and not _QUESTION_LIKE.search(q):
            return None
        rest = a[len(q):].lstrip(" \t\r\n:：")
        return ("prefix", rest) if rest.strip() else ("ghost", "")
    return None


def is_answer_stem_repair(q_text: str | None, old_a: str | None,
                          new_a: str | None) -> bool:
    """`old_a` 经重复题干修复恰好得到 `new_a`（供缩量保护豁免修复类变化）。"""
    hit = answer_stem_repair(q_text, old_a)
    return bool(hit) and hit[1].strip() == (new_a or "").strip()
