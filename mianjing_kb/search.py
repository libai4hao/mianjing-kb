# -*- coding: utf-8 -*-
"""P3-① search：面经库.db 混合检索（keyword FTS + 向量 KNN + RRF 融合）。

- kw：整句 FTS5 trigram（查询串 ≥3 字符）→ 整句命中不了时退到**拉丁实体词项**（F1）→ LIKE 兜底
- vec：bge-small-zh-v1.5 (fastembed ONNX, 512维) 对 vec_questions 做 KNN——需先跑 embed_questions.py
- hybrid：双路各取 top n → RRF 融合 score=Σ 1/(60+rank) → 并列时命中查询实体词的题优先
用法：
    python -m mianjing_kb.search "HashMap 扩容"                     # 默认 hybrid（无向量表 / 无 sqlite_vec / 模型不可用都自动降级 kw）
    python -m mianjing_kb.search "端口" --topic MySQL --limit 5
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb.kb import config  # noqa: E402
from mianjing_kb.kb.db import ANSWER_BLANK_SQL  # noqa: E402
from mianjing_kb.kb.textnorm import normalize_search_text  # noqa: E402

OUT_DB = Path(config.BUILD_DIR) / "面经库.db"
RRF_K = 60

# ---------- 相关性下限 / 弃答（2026-12-15，P0-3）----------
# 没有下限时，域外问题（"海水稻在火星上的种植方案"）永远能拿到 10 条结果，RAG 上游永远
# 以为"有资料"。下限标定在向量通道的最近距离上（vec0 默认 L2，bge 向量已归一）：
#   生产库 19,689 题 / bge-small-zh-v1.5，2026-12-15 实测
#   域内 44 条金标：最近距离 max 0.8235；域外 6 条：min 0.8856 → 取中点 0.85。
# 换向量模型（如 bge-m3）必须重新标定；阈值只作用在向量通道，kw 降级路径没有距离可用。
RELEVANCE_FLOOR = 0.85

# ---------- 未回填过滤字段的自诊断（P1-2）----------
# 生产库 19,689 题里 `quality` 只有 2 行有值（0.01%），却作为公开过滤条件暴露：
# 用户 `--quality 重复` 拿到 0 条，会误判"库里没有重复题"。字段本身没坏（枚举与
# 回填链路都在 batch_label），只是回填没跑，所以这里不做"删功能"，而是让过滤在
# 覆盖率过低时直接报错，把假功能变成显式失败。
QUALITY_MIN_COVERAGE = 0.01

# P1-4：偏好加权（qtype/difficulty 准确率 0.75，不适合当硬过滤）的 RRF 奖励分。
# RRF 单路第 1 名约 0.0164，0.004 相当于往前挪 2~3 个名次：能提权但不盖过双路命中。
PREFERENCE_BONUS = 0.004

# S3b（2026-12-18）：RAG 路径候选池加宽。原 rag_contexts 调 hybrid_search 时两路各取
# pool=30、融合后只留 24 条（limit=12 时），金标常停在单路 30~300 名、融合 25~300 名之间，
# 永远进不了 rerank。标定集离线实验（calibration only）：两路池 30→300、融合候选上限
# 24→48 后，正样本 top12 命中 0.694→0.806、top20 0.694→0.889，单查询耗时 0.2s 量级。
RAG_ROUTE_POOL = 300      # 单路（keyword/vector）候选池
RAG_FUSED_MAX = 48        # 去重前融合候选上限（原为 24）
# 宽池后 keyword 路（尤其 ngram OR 兜底层）条目数远多于向量路，等权 RRF 会把向量前十的
# 金标挤到融合 15 名左右。标定集活体探针（w_kw∈{1.0,0.85,0.7,0.55,0.4,0.25}）：
# w_kw=0.85 时正样本 r@12 0.750→0.778、r@20 0.861→0.917、cov@20 0.819→0.875 最优；
# 权重再低（≤0.55）反向下降。只作用于 hybrid_search 主路径，rrf_fuse 默认仍等权。
HYBRID_KW_WEIGHT = 0.85

# S3b-deep（2026-12-18）：三条深漏召回（golden#36 GET POST / golden#39 索引 / var09）
# 的窄修复。calibration only 离线实测（不改 holdout）：
# 1) 口语归一仅做窄词表（只把"咋办/咋整/咋弄"→"怎么办"），不要泛化"啥→什么"——
#    var03 "redis有啥优点缺点" 泛化后从 top20 内跌出（回归）。
# 2) 关键词阶梯：前面几级只用 1~4 条命中时（golden#36 的整句短语层仅 3 条无关行）
#    会阻断 n-gram 兜底层；不足 KEYWORD_FALLBACK_MIN_ROWS 时改用 n-gram 结果。
# 3) 向量 OOV 碰撞：bge-small-zh 把词表外拉丁词映射成同一个 [UNK] 向量，
#    "GET POST" 的前两条近邻 distance 都是 0.0（Two Sum / Bloom Filter）。两条近零距离
#    且关键词精确层很薄时降级纯关键词（→ insufficient=None 未判过，不误报"资料充分"）。
QUERY_COLLOQUIAL_MAP = (("咋办", "怎么办"), ("咋整", "怎么办"), ("咋弄", "怎么办"))
KEYWORD_FALLBACK_MIN_ROWS = 5
VEC_OOV_COLLISION_EPS = 0.005


def normalize_query_text(query: str) -> str:
    """查询侧归一：在索引同口径 normalize_search_text 之上做窄口语词替换。"""
    out = normalize_search_text(query or "")
    for src, dst in QUERY_COLLOQUIAL_MAP:
        out = out.replace(src, dst)
    return out


class FilterUnavailable(RuntimeError):
    """过滤字段在当前库里几乎没有数据，继续过滤只会得到误导性的空结果。"""


def _guard_quality_filter(con, quality: str | None) -> None:
    if not quality:
        return
    total = con.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    filled = con.execute(
        "SELECT COUNT(*) FROM questions WHERE quality IS NOT NULL "
        "AND TRIM(quality) NOT IN ('', '[]')").fetchone()[0]
    if total and filled / total < QUALITY_MIN_COVERAGE:
        raise FilterUnavailable(
            f"quality 字段在当前库只有 {filled}/{total} 行有值"
            f"（{filled / total:.2%} < {QUALITY_MIN_COVERAGE:.0%}），"
            f"按 quality={quality!r} 过滤只会得到误导性的空结果；"
            "该字段需先由 batch_label 回填后才能作为过滤条件")

# ---------- F1：英文实体词路由与加权（2026-11-22）----------
# bge-small-zh 分词器把词表外拉丁词整词映射成单个 [UNK]，ThreadLocal/Kafka/JVM/Redis/HashMap
# 在向量层余弦 = 1.0000；整句短语匹配又命中不了"X 是什么"这类提问 → 两路同时失明。
# 兜底：拉丁实体词单独走 FTS 词项；融合分并列时命中实体的题优先（不做分数加权，见 entity_tiebreak）。
LATIN_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+#.\-]{1,}")
ENTITY_MIN_LEN = 3                      # trigram 下限：<3 字符无法作为 FTS 词项
ENTITY_ROUTE_MAX_CJK = 6                # 只有"实体 + 少量中文"的短问句才退到词项路由


def _cjk_count(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def latin_terms(query: str) -> list[str]:
    """抽取查询里的拉丁实体词（JVM/Redis/HashMap…），按出现顺序、忽略大小写去重。"""
    seen: set[str] = set()
    out: list[str] = []
    for m in LATIN_TERM_RE.finditer(query or ""):
        term = m.group(0).rstrip(".-_")
        if len(term) < ENTITY_MIN_LEN or term.lower() in seen:
            continue
        seen.add(term.lower())
        out.append(term)
    return out


def entity_route_terms(query: str) -> list[str]:
    """F1 词项路由/实体聚焦适用的词：仅"单实体 + 少量中文"的短问句。

    多实体长问句（"什么是 Spring 框架，它有哪些主要模块"、"GET POST 区别和 HTTP 状态码"）
    一旦按实体 OR 召回，30 条泛实体行会把正确的向量邻居淹掉——实测 50 条金标
    recall@5 0.6932→0.5909。所以只对"ThreadLocal 是什么"这类单实体短问启用。
    """
    terms = latin_terms(query)
    if len(terms) != 1 or _cjk_count(query) > ENTITY_ROUTE_MAX_CJK:
        return []
    return terms


# ---------- 第三级降级：拉丁词项 + 中文 3-gram 的 OR 检索（2026-12-15，P0-2）----------
# 现状：自然语言问句（"HashMap 的工作原理是什么"）在整句 FTS 短语、单实体路由、整句 LIKE
# 三级之后恒为 0 行——实测 44 条可记分金标里 27 条关键词通道返回空，RRF 退化成纯向量。
# 这里补最后一层：把查询拆成"拉丁实体词 + 中文 3-gram"，FTS 用 OR 组合后按 bm25 排序。
# 只用 3-gram：FTS5 trigram 索引无法匹配 <3 字符的短语（实测 `"索引"` 命中 0 行），
# 2-gram 只能走 LIKE 全表扫，收益低、代价高，不进这一层。
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
NGRAM_MAX_TERMS = 24


def ngram_terms(query: str) -> list[str]:
    """第三级降级的 OR 词项：拉丁实体词 + 中文 3-gram，按出现顺序去重。

    超长查询按 `NGRAM_MAX_TERMS`（24）**截断尾部**，等价于只检索前半句——这是有意的：
    2026-12-15 实测（49 字查询 / 38 项），不截断时 top10 里有 6 条变成无关题
    （Spirng MVC 执行流程 / Executors 线程池 / Netty / 动画演示），OR 项变多会把
    bm25 排序稀释掉；耗时反而没有差别（93~103 ms）。上限只在"连续中文 >26 字或多个
    长 run"的查询上触发，金标 50 条无一条触发（实测最大 18 项）。
    """
    out: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        if term and term not in seen:
            seen.add(term)
            out.append(term)

    for term in latin_terms(query):
        add(term)
    for run in CJK_RUN_RE.findall(query or ""):
        for i in range(len(run) - 2):
            add(run[i:i + 3])
    return out[:NGRAM_MAX_TERMS]


def _or_fts_query(terms: list[str]) -> str:
    """OR 组合的 FTS5 查询串：每个词项都加引号当字面量，避免 MATCH 语法字符炸掉。"""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)


class VectorUnavailable(RuntimeError):
    """向量模型不可用（未下载/ONNX 初始化失败/推理异常），可安全降级到关键词。"""


def _con(db_path: Path):
    """检索是只读操作：mode=ro 打开（不建库、不改 journal mode、不写 WAL）。

    候选 #44/#23：默认 sqlite3.connect 以读写打开，评测/演示会把 DELETE 库
    切到 WAL 或触发 hot-journal 恢复——只读工具不得有这些副作用。
    """
    import sqlite3
    from mianjing_kb.kb import db as kbdb
    con = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    con.row_factory = sqlite3.Row
    try:  # vec0 虚表需要扩展；文件库无向量表时跳过
        import sqlite_vec
        con.enable_load_extension(True)
        try:
            sqlite_vec.load(con)
        finally:
            con.enable_load_extension(False)
    except Exception:  # noqa: BLE001 —— 评审 T71：缺包 / DLL 缺失 / 无 enable_load_extension
        pass            # 都只影响向量通道；kw 与 hybrid 的关键词降级必须照常可用（模块 docstring 承诺）
    return con


# F2（2026-11-22）：source_path 原先只按 dc.mirror_hash=q.doc_hash 连接，正常进库文档
# （questions.doc_hash = 源 doc_hash）连不上 doc_contents，source_path 恒空。改为 doc_hash 优先、
# mirror_hash 兜底（孤儿 md 题的 doc_hash 就是镜像哈希）。生产有 48 个 doc_hash 对应多份 md
# （同一原文在库内的多份镜像），用标量子查询挑一条，避免 JOIN 把一行题放大成多行。
_MD_REL_BY = ("SELECT md_rel FROM doc_contents WHERE {col} = q.doc_hash "
              "ORDER BY (md_rel NOT LIKE '题库/%'), length(md_rel), md_rel LIMIT 1")
_MD_BY_DOC = _MD_REL_BY.format(col="doc_hash")
_MD_BY_MIRROR = _MD_REL_BY.format(col="mirror_hash")
_MD_PICK = f"COALESCE(({_MD_BY_DOC}), ({_MD_BY_MIRROR}))"

_JOIN = " LEFT JOIN documents d ON d.doc_hash=q.doc_hash "
_SELECT = ("SELECT q.qid, q.q_key, q.doc_hash, q.q_text, q.qtype, q.topic, q.difficulty, "
           "q.tags_json, q.position, q.quality, "
           f"COALESCE(d.file_name, {_MD_PICK}) AS source, "
           f"{_MD_PICK} AS source_path, q.a_text ")
VEC_OVERSAMPLE = 4          # 多选/标签只能在 KNN 后过滤，先过采样再截断
# 2026-12-23 性能评审 P0-2：只有默认可见性过滤（空答案/质量状态）时不需要 ×4——
# 生产库空答案占比约 14%，取 limit=300 时 1.25×（375 条）通常已够，不足再由补采循环兜底。
# 带 tags/position/quality 或旧表无 metadata 时保留 ×4，避免补采起点与上限同时变低。
VEC_OVERSAMPLE_VISIBLE = 1.25
VEC_MAX_CANDIDATES = 512    # 小 pool 的补采上限（同时是补采下限，避免 k 只涨到几十）
# 2026-12-22 评审 P1-8：大 pool（RAG pool=300 → 初始 k=1200）本来就超过 VEC_MAX_CANDIDATES，
# 旧实现的补采循环 `while ... k < VEC_MAX_CANDIDATES` 永不进入（死代码），声明的上限也被
# 实际取数突破。补采上限按"初始 k × 该系数"与 VEC_MAX_CANDIDATES 取大：既不截断初始请求，
# 也给大 pool 留一次补采的余量。
VEC_GROW_HEADROOM = 2
# 2026-12-22 复核 P2-7：系数让上限随请求线性增长，CLI `--limit` 无上界时仍可能逼近全表；
# 加一道绝对硬顶（与"防止极端过滤把 k 放大到全表"的原意一致）。
VEC_HARD_CAP = 4096


def _oversample_plan(limit: int, post: bool,
                     multiplier: float = VEC_OVERSAMPLE) -> tuple[int, int]:
    """(初始 k, 补采上限)。无后过滤时两者都等于 limit（k=limit 就是精确结果）。

    补采上限始终按重型后过滤口径（×4）计算，所以即使初始用 ×1.25 起跑，过滤偏重时
    仍能逐次翻倍到与旧实现相同的上限，不会因初始值变小而少召回。
    """
    limit = max(1, int(limit))
    if not post:
        return limit, limit
    k0 = min(max(int(limit * multiplier), limit), VEC_HARD_CAP)
    heavy_k0 = min(max(limit * VEC_OVERSAMPLE, limit), VEC_HARD_CAP)
    cap = min(max(VEC_MAX_CANDIDATES, heavy_k0 * VEC_GROW_HEADROOM), VEC_HARD_CAP)
    return k0, max(cap, k0)


def _tag_values(tags) -> list[str]:
    vals = [tags] if isinstance(tags, str) else list(tags or [])
    return [str(t).strip().lower() for t in vals if str(t).strip()]


def _has_answer_state(con) -> bool:
    """旧库/精简测试库可能没有 answer_state 列；有列时才按状态过滤。"""
    return any(r[1] == "answer_state" for r in con.execute("PRAGMA table_info(questions)"))


def _visibility_filter(con) -> str:
    """检索默认隐藏空答案与人工判定非题的 rejected/toc_noise 行（库内仍保留可审计）。"""
    blank = ANSWER_BLANK_SQL.replace("a_text", "q.a_text")
    filt = " AND NOT " + blank
    if _has_answer_state(con):
        filt += " AND COALESCE(q.answer_state,'') NOT IN ('rejected','toc_noise')"
    return filt


def _sql_filters(topic: str | None = None, qtype: str | None = None,
                 difficulty: int | None = None, position: str | None = None,
                 quality: str | None = None, tags=None) -> tuple[str, list]:
    """questions 侧过滤 SQL（alias=q）。数组字段用 json_each，标签走 question_tags。

    这些条件在 vec 查询里是 KNN 之后的 SQL 过滤，所以调用方要先过采样；
    topic/qtype/difficulty 在 vec metadata 可用时优先下推到 KNN。
    """
    filt, params = "", []
    if topic:
        filt += " AND q.topic=?"
        params.append(topic)
    if qtype:
        filt += " AND q.qtype=?"
        params.append(qtype)
    if difficulty is not None:
        filt += " AND q.difficulty=?"
        params.append(int(difficulty))
    if position:
        filt += " AND EXISTS (SELECT 1 FROM json_each(q.position) WHERE value=?)"
        params.append(position)
    if quality:
        filt += " AND EXISTS (SELECT 1 FROM json_each(q.quality) WHERE value=?)"
        params.append(quality)
    for tag in _tag_values(tags):
        filt += (" AND EXISTS (SELECT 1 FROM question_tags qt "
                 "WHERE qt.qid=q.qid AND qt.tag_norm=?)")
        params.append(tag)
    return filt, params


def keyword_search(con, query: str, limit: int = 10, topic: str | None = None,
                   qtype: str | None = None, difficulty: int | None = None,
                   position: str | None = None, quality: str | None = None,
                   tags=None, allow_entity_route: bool = True,
                   allow_ngram_fallback: bool = True) -> list[dict]:
    # 查询侧与索引侧必须同口径归一（build_db 写库时已做部首归一）
    query = normalize_query_text(query)
    _guard_quality_filter(con, quality)
    filt, params = _sql_filters(topic, qtype, difficulty, position, quality, tags)
    filt = _visibility_filter(con) + filt

    def run_fts(fts_query: str) -> list:
        # FTS5 MATCH 语法敏感（? " 等会炸），trigram 下用引号短语查询最稳：
        # 原文任意串 → "..." 字面匹配，内部双引号双写转义。
        return con.execute(
            _SELECT + "FROM questions_fts f JOIN questions q ON q.qid=f.rowid" + _JOIN +
            "WHERE questions_fts MATCH ?" + filt + " ORDER BY rank LIMIT ?",
            [fts_query, *params, limit]).fetchall()

    def run_like(needles: list[str]) -> list:
        """LIKE 兜底（短查询、FTS 无结果）也要按相关度取前 N，不能直接 `ORDER BY qid`。

        排序分三层：题干与关键词完全相等 → 题干包含 → 仅答案包含；同层内题干里出现
        次数多的优先、题干更短（更聚焦）优先，最后才用 qid 做稳定平局。
        否则两字词（如“并发”）命中几百题时，返回的是入库最早那批，跟相关度无关。
        """
        if not needles:
            return []
        cond = " OR ".join(["(q.q_text LIKE ? OR q.a_text LIKE ?)"] * len(needles))
        q_only = " OR ".join(["q.q_text LIKE ?"] * len(needles))
        exact = ",".join(["?"] * len(needles))
        occur = " + ".join(
            ["(length(q.q_text) - length(replace(q.q_text, ?, '')))"] * len(needles))
        order = (
            f" ORDER BY CASE WHEN q.q_text IN ({exact}) THEN 0 ELSE 1 END,"
            f" CASE WHEN ({q_only}) THEN 0 ELSE 1 END,"
            f" -({occur}), length(q.q_text), q.qid LIMIT ?")
        like_params = [p for n in needles for p in (f"%{n}%", f"%{n}%")]
        params_like = (like_params + params + needles
                       + [f"%{n}%" for n in needles] + needles + [limit])
        return con.execute(
            _SELECT + "FROM questions q" + _JOIN + "WHERE (" + cond + ")" + filt + order,
            params_like).fetchall()

    rows: list = []
    if len(query) >= 3:
        rows = run_fts('"' + query.replace('"', '""') + '"')
    route = entity_route_terms(query) if allow_entity_route else []
    if not rows and route:
        # F1："ThreadLocal 是什么"整句在原题里不存在；退到实体词项（"ThreadLocal"）
        rows = run_fts('"' + route[0].replace('"', '""') + '"')
    if not rows and query:
        rows = run_like([query])
    if not rows and route:
        rows = run_like(route)
    if (allow_ngram_fallback and len(rows) < KEYWORD_FALLBACK_MIN_ROWS
            and not (route and rows)
            and not any(query.lower() in (r["q_text"] or "").lower() for r in rows)):
        # P0-2：前面几级没有命中或只命中极少（<KEYWORD_FALLBACK_MIN_ROWS）时→ 拉丁词项 +
        # 中文 3-gram 的 OR 检索，按 bm25 排序取前 N。小命中时精确层往往是无关噪声行，
        # 会阻断 ngram 兜底；只有 ngram 返回更多行时才替换，避免丢掉精确命中的金标。
        # 实体词路由已精确命中、或精确层题面本身包含整句查询时不替换（既有口径）。
        terms = ngram_terms(query)
        if len(terms) >= 2:
            ng = run_fts(_or_fts_query(terms))
            if len(ng) > len(rows):
                rows = ng
    return [dict(r) for r in rows]


def has_vec_table(con) -> bool:
    return con.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='vec_questions'").fetchone()[0] > 0


def vector_search(con, query: str, limit: int = 10, topic: str | None = None,
                  qtype: str | None = None, difficulty: int | None = None,
                  position: str | None = None, quality: str | None = None,
                  tags=None, diagnostics: dict | None = None) -> list[dict]:
    """向量通道：vec_questions 上的 KNN。

    L8：`vec_questions` 是 vec0 虚表，没有 sqlite_vec 扩展时连 SELECT 都做不到。
    原来这条 `import` 直接抛 ImportError，绕过 `hybrid_search` 的降级（只捕
    `VectorUnavailable`），与模块 docstring「无向量表自动降级 kw」的承诺不符。
    现在先探活扩展、再加载模型——缺扩展时按"不可用"降级，且不会白下载模型。
    """
    try:
        import sqlite_vec  # noqa: F401 —— 仅探活：真正加载在 `_con()`
    except ImportError as ex:
        raise VectorUnavailable(f"sqlite_vec 未安装，向量通道不可用：{ex}") from ex
    _guard_quality_filter(con, quality)
    from mianjing_kb.embed_questions import embed_texts, vec_metadata_ready  # 惰性加载模型
    try:
        # 与索引侧同口径归一：库里 11.21% 的题面含康熙部首，不归一会让向量通道也失明
        vec = embed_texts([normalize_query_text(query)])[0]
    except Exception as ex:  # noqa: BLE001 —— 模型下载/ONNX/推理失败统一视为可降级
        raise VectorUnavailable(f"向量模型不可用：{type(ex).__name__}: {ex}") from ex
    # 评审 T71：扩展可 import 但 `load()` 失败时（`_con()` 已降级），vec0 虚表不可用，
    # 必须统一转 VectorUnavailable——否则 hybrid 降级不了，连 kw 通道也会被 `_con()` 抛错连累。
    # 探针放在模型之后：既有"模型不可用"的诊断文案与用例保持不变。
    try:
        con.execute("SELECT vec_version()").fetchone()
    except Exception as ex:  # noqa: BLE001
        raise VectorUnavailable(
            f"sqlite_vec 扩展未加载，向量通道不可用：{type(ex).__name__}: {ex}") from ex
    meta = vec_metadata_ready(con)
    # 标量字段可下推；多选/标签只能在 KNN 后过滤。旧表没有 metadata 时，
    # topic/qtype/difficulty 也是后过滤，必须一起纳入过采样判断。
    # 空答案/质量状态过滤始终在 KNN 之后做（不在 vec metadata 里），必须过采样。
    post = True
    filt, params = _sql_filters(
        None if meta else topic, None if meta else qtype,
        None if meta else difficulty, position, quality, tags)
    filt = _visibility_filter(con) + filt
    meta_filt, meta_params = "", []
    if meta:
        if topic:
            meta_filt += " AND v.topic=?"
            meta_params.append(topic)
        if qtype:
            meta_filt += " AND v.qtype=?"
            meta_params.append(qtype)
        if difficulty is not None:
            meta_filt += " AND v.difficulty=?"
            meta_params.append(int(difficulty))

    def run(k: int) -> list[dict]:
        rows = con.execute(
            _SELECT + ", q.qid AS _qid, v.distance "
            "FROM vec_questions v JOIN questions q ON q.qid=v.rowid" + _JOIN +
            "WHERE v.embedding MATCH ? AND k = ?" + meta_filt + filt + " ORDER BY distance",
            [sqlite_vec.serialize_float32(vec), int(k), *meta_params, *params]).fetchall()
        return [{k2: v2 for k2, v2 in dict(r).items() if k2 != "_qid"} for r in rows]

    # 只有后过滤时才放大候选；没有后过滤时 k=limit 就是精确结果。
    # 2026-12-22 评审 P1-8：上限按请求量取 max（见 `_oversample_plan`），并在 diagnostics
    # 里如实报出"取了多大 k / 还差多少条"，不再让"池被截断"静默发生。
    # 2026-12-23 性能评审 P0-2：只有默认可见性过滤时用 ×1.25 起步；tags/position/quality
    # 或旧表无 metadata（topic/qtype/difficulty 也是后过滤）仍用 ×4。
    heavy_post = bool(tags or position or quality or not meta)
    k, cap = _oversample_plan(limit, post,
                              VEC_OVERSAMPLE if heavy_post else VEC_OVERSAMPLE_VISIBLE)
    rows = run(k)
    while post and len(rows) < limit and k < cap:
        k = min(k * 2, cap)
        rows = run(k)
    if diagnostics is not None:
        diagnostics["vec_k"] = k
        # 向量通道**自己**的候选池缺口（不是 hybrid/rag 最终返回条数的缺口）；
        # 与 refresh 的 `kind: "vec_short"`（向量表行数不足）同名异义，故加 pool_ 前缀。
        diagnostics["vec_pool_short"] = max(0, int(limit) - len(rows))
    return rows[:limit]


def rrf_fuse(rank_a: list[int], rank_b: list[int], k: int = RRF_K,
             weight_a: float = 1.0, weight_b: float = 1.0) -> list[tuple[int, float]]:
    """两路排名融合：score = Σ w/(k+rank)，rank 从 1 起。返回 [(qid, score)] 按 score 降序。"""
    scores: dict[int, float] = {}
    for rank, qid in enumerate(rank_a, 1):
        scores[qid] = scores.get(qid, 0.0) + weight_a / (k + rank)
    for rank, qid in enumerate(rank_b, 1):
        scores[qid] = scores.get(qid, 0.0) + weight_b / (k + rank)
    return sorted(scores.items(), key=lambda x: -x[1])


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "").lower()


def _row_has_term(row: dict, term: str) -> bool:
    # 去空白匹配：'SpringBoot' 要能命中原文的 'Spring Boot'、'ThreadLocal' 命中 'Thread Local'
    return _norm_text(term) in _norm_text((row.get("q_text") or "") + "\n"
                                          + (row.get("a_text") or ""))


def entity_tiebreak(fused: list[tuple[int, float]], by_qid: dict[int, dict],
                    terms: list[str]) -> list[tuple[int, float]]:
    """F1：融合分**完全并列**时，命中查询拉丁实体词的题优先——只破并列，不改分。

    早前版本用"加 0.0041 分"的加权，实测 50 条金标 recall@5 0.6932→0.5795、MRR 0.6508→0.47：
    0.0041 相当于 15 个 rank 槽（相邻 rank 差 1/61-1/62≈0.00026），把大量泛实体行（Java/MySQL/Redis）
    顶到了正确题前面。改为只做并列破除，零改分、零回归。
    """
    if not terms:
        return fused

    def hit(qid: int) -> bool:
        row = by_qid.get(qid) or {}
        return any(_row_has_term(row, t) for t in terms)

    return sorted(fused, key=lambda x: (-x[1], not hit(x[0])))


def _dedupe_by_qnorm(con, fused: list[tuple[int, float]], by_qid: dict[int, dict],
                     diagnostics: dict | None = None) -> list[tuple[int, float]]:
    """P1-3：按归一题干（q_norm_hash + topic）去重，保留分数最高的那条并聚合来源。

    生产库 38% 的行是重复题（4,626 组 / 7,486 条冗余），不去重时 top10 里不同归一题
    中位只有 7 个。去重必须发生在截断之前，否则重复行会把后面不同的题挤出去。
    """
    qnorms = _qnorm_hashes(con, [qid for qid, _s in fused])
    seen: dict[str, dict] = {}
    out: list[tuple[int, float]] = []
    for qid, score in fused:
        row = by_qid[qid]
        row["_qnorm_hash"] = qnorms.get(qid)
        key = _exact_key(row)
        rep = seen.get(key)
        if rep is not None:
            _merge_sources(rep, row)
            continue
        row["_duplicates"] = 1
        seen[key] = row
        out.append((qid, score))
    if diagnostics is not None:
        diagnostics["deduped"] = len(out)
    return out


def _apply_preference(fused: list[tuple[int, float]], by_qid: dict[int, dict],
                      prefer_qtype: str | None, prefer_difficulty: int | None,
                      ) -> list[tuple[int, float]]:
    """P1-4：qtype/difficulty 的标注准确率只有 0.75，硬过滤会静默丢掉四分之一的正确题。

    保留 `--qtype/--difficulty` 的硬过滤语义（用户明确要求时就该过滤），另给一组
    "偏好"参数：命中的行加一个 RRF 奖励分（约等于往前挪 2~3 个名次），不命中的不剔除。
    """
    if prefer_qtype is None and prefer_difficulty is None:
        return fused
    out: list[tuple[int, float]] = []
    for qid, score in fused:
        row = by_qid.get(qid) or {}
        bonus = 0.0
        if prefer_qtype is not None and row.get("qtype") == prefer_qtype:
            bonus += PREFERENCE_BONUS
        if prefer_difficulty is not None and row.get("difficulty") == prefer_difficulty:
            bonus += PREFERENCE_BONUS
        out.append((qid, score + bonus))
    # 稳定排序：奖励分相同的行保持原融合顺序
    return sorted(out, key=lambda x: -x[1])


def hybrid_search(con, query: str, limit: int = 10, topic: str | None = None,
                  qtype: str | None = None, difficulty: int | None = None,
                  position: str | None = None, quality: str | None = None,
                  tags=None, pool: int = 30, diagnostics: dict | None = None,
                  allow_ngram_fallback: bool = True,
                  relevance_floor: float | None = RELEVANCE_FLOOR,
                  dedupe: bool = True,
                  prefer_qtype: str | None = None,
                  prefer_difficulty: int | None = None) -> list[dict]:
    kw = keyword_search(con, query, pool, topic, qtype, difficulty, position, quality, tags,
                        allow_entity_route=False, allow_ngram_fallback=allow_ngram_fallback)

    def kw_fallback() -> list[dict]:
        # 无向量层时才用实体词项兜底：有向量层时词项路由的 30 条泛实体行会淹掉向量邻居
        rows = keyword_search(con, query, pool, topic, qtype, difficulty, position, quality, tags,
                              allow_entity_route=True,
                              allow_ngram_fallback=allow_ngram_fallback)
        by = {r["qid"]: r for r in rows}
        fused = [(r["qid"], 0.0) for r in rows]
        if dedupe:
            fused = _dedupe_by_qnorm(con, fused, by, diagnostics)
        fused = _apply_preference(fused, by, prefer_qtype, prefer_difficulty)
        # 与主路径同契约：每行都带 rrf（降级路径没有向量分，基线 0.0 + 偏好奖励）。
        # 早前直接 `return [by[qid] ...]`，降级时返回行缺 rrf 键，下游读 row["rrf"] 会 KeyError。
        return [{**by[qid], "rrf": round(score, 5)} for qid, score in fused[:limit]]

    if not has_vec_table(con):
        if diagnostics is not None:
            diagnostics["vector"] = "absent"
            # P0-3 补口（2026-12-15）：降级成纯 kw 时**没有做**任何相关性判定，
            # 不能让上游以为"资料充分"。见 rag_contexts 的 relevance_checked。
            diagnostics["relevance_checked"] = False
        return kw_fallback()
    try:
        if diagnostics is not None:
            vs = vector_search(con, query, pool, topic, qtype, difficulty, position, quality, tags,
                               diagnostics=diagnostics)
        else:
            # 2026-12-22 复核 P2-8：diagnostics 缺省时不传 kwarg，兼容固定签名的外部替身/包装
            vs = vector_search(con, query, pool, topic, qtype, difficulty, position, quality, tags)
    except VectorUnavailable as ex:
        # 模型/推理不可用 → 关键词降级；向量表损坏等其它错误不吞。
        if diagnostics is not None:
            diagnostics["vector"] = "unavailable"
            diagnostics["why"] = str(ex)
            diagnostics["relevance_checked"] = False
        return kw_fallback()
    if diagnostics is not None:
        diagnostics["vector"] = "ok"
    # S3b-deep：向量 OOV 碰撞降级。前两条近邻距离都 ≈0（余弦 1.0）且关键词精确层
    # （关掉 ngram 兜底）不足 KEYWORD_FALLBACK_MIN_ROWS 时，向量路是词表外拉丁词的
    # 同向量垃圾（"GET POST"→Two Sum/Bloom Filter）；此时丢弃向量路做纯 kw（ngram 兜底），
    # 且 relevance_checked=False（没判过，不要误报"资料充分"）。精确层充足时不降级
    # （"Spring Boot" 虽也碰撞，但需要向量路补召回，金标才能进 top20）。
    collision = (len(vs) >= 2
                 and vs[0].get("distance") is not None and vs[1].get("distance") is not None
                 and vs[0]["distance"] <= VEC_OOV_COLLISION_EPS
                 and vs[1]["distance"] <= VEC_OOV_COLLISION_EPS)
    if collision:
        precise = keyword_search(con, query, pool, topic, qtype, difficulty, position,
                                 quality, tags, allow_entity_route=False,
                                 allow_ngram_fallback=False)
        if len(precise) < KEYWORD_FALLBACK_MIN_ROWS:
            vs = []
            if diagnostics is not None:
                diagnostics["vector"] = "oov_collision_kw_only"
                diagnostics["relevance_checked"] = False
    # P0-3：弃答判定用**向量通道**的最近距离（融合前、实体聚焦前），
    # 不能用融合后的 top-N——RRF 会把最相近的向量行挤到 kw 行后面，误判成"没有相近题"。
    best_distance = min((r.get("distance") for r in vs if r.get("distance") is not None),
                        default=None)
    if diagnostics is not None:
        diagnostics["best_distance"] = (round(best_distance, 4)
                                        if best_distance is not None else None)
        diagnostics["relevance_checked"] = (relevance_floor is not None
                                            and best_distance is not None)
    if (relevance_floor is not None and best_distance is not None
            and best_distance > relevance_floor):
        if diagnostics is not None:
            diagnostics["insufficient"] = True
            diagnostics["relevance_floor"] = relevance_floor
        return []
    terms = latin_terms(query)
    route = entity_route_terms(query)
    if route:
        # F1：单实体短问 —— 向量把 Kafka 当成 ThreadLocal 的等价物（余弦 1.0，distance 0.00），
        # 只有把不含该实体的候选剔掉，语义通道才可能把正确的题顶上来。
        focused = [r for r in vs if _row_has_term(r, route[0])]
        if focused:
            vs = focused
            if diagnostics is not None:
                diagnostics["entity_focus"] = route[0]
    by_qid = {r["qid"]: r for r in kw + vs}
    fused = entity_tiebreak(rrf_fuse([r["qid"] for r in kw], [r["qid"] for r in vs],
                                     weight_a=HYBRID_KW_WEIGHT),
                            by_qid, terms)
    if diagnostics is not None and terms:
        diagnostics["entity_terms"] = terms
    if dedupe:
        fused = _dedupe_by_qnorm(con, fused, by_qid, diagnostics)
    fused = _apply_preference(fused, by_qid, prefer_qtype, prefer_difficulty)
    out = []
    for qid, score in fused[:limit]:
        out.append({**by_qid[qid], "rrf": round(score, 5)})
    return out


def rag_contexts(con, query: str, limit: int = 6, topic: str | None = None,
                 qtype: str | None = None, difficulty: int | None = None,
                 position: str | None = None, quality: str | None = None,
                 tags=None, a_max: int = 800,
                 max_context_chars: int | None = 6000,
                 relevance_floor: float | None = RELEVANCE_FLOOR,
                 prefer_qtype: str | None = None,
                 prefer_difficulty: int | None = None) -> dict:
    """P3-③：RAG 管线结构化输出——直接可作为 LLM prompt 的 context 组装体。

    D-35：先按 q_norm_hash/规范化题干做精确去重，再按 canonical_id 做同簇软去重；
    代表条目聚合来源。D-36：按检索排序分配全局字符预算，不平均截断所有答案。
    P0-3：向量通道最近距离高于 `relevance_floor` 时返回 `insufficient: true`、
    `contexts: []`，由生成层转"资料不足"，不再把域外问题硬凑成 10 条资料。

    P0-3 补口（2026-12-15）：`insufficient` 现在是**三态**——
    `True`（判过、确实没有相近题）/ `False`（判过、有相近题）/
    `None`（**没判过**，例如向量通道不可用降级成纯 kw，或调用方关了 `relevance_floor`）。
    纯 kw 通道没有任何相关性下限（bm25 跨查询不可比；实测"只走 n-gram 兜底层"
    在域内 59% / 域外 67% 的查询上都成立，不具备区分度），所以降级时必须如实说
    "没判过"，而不是静默返回 `false` 让上游以为资料充分。`relevance_checked` 与之配套。

    S3a（契约 2，2026-12-18）：输出带 `schema_version: "1"`；
    `max_context_chars=None` 表示不做字符预算（/answer 路径预算统一归 localrag
    在 rerank 之后按 token 做）；`a_max<=0` 表示单条答案不截断。legacy 默认
    （6000 字预算 / 单条 800 字）保持不变。
    """
    if max_context_chars is not None and max_context_chars < 0:
        raise ValueError("max_context_chars 不能为负")
    diag: dict = {}
    # 去重会减少条数，先多取一些候选，保持去重后的排序不变。
    fused_n = max(limit, min(limit * 4, RAG_FUSED_MAX))
    rows = hybrid_search(con, query, fused_n, topic, qtype, difficulty, position, quality, tags,
                        pool=max(RAG_ROUTE_POOL, fused_n),
                        diagnostics=diag, relevance_floor=relevance_floor,
                        prefer_qtype=prefer_qtype, prefer_difficulty=prefer_difficulty,
                        dedupe=False)   # 下面自己做精确去重 + 同簇软去重，别在这里先做一遍
    rows = [dict(r) for r in rows]
    qnorms = _qnorm_hashes(con, [r["qid"] for r in rows])
    for r in rows:
        r["_qnorm_hash"] = qnorms.get(r["qid"])
    srcs = _answer_sources(con, [r["qid"] for r in rows])
    for r in rows:
        r["answer_source"] = srcs.get(r["qid"], "")
    rows = _dedupe_exact(rows)
    rows = _dedupe_clusters(con, rows)
    contexts = [_context_of(r, a_max) for r in rows][:limit]
    if max_context_chars is None:
        # 不做字符预算：如实统计总字数，预算交给下游（localrag rerank 后按 token）
        chars = sum(len(c["question"]) + len(c["answer"]) for c in contexts)
    else:
        contexts, chars = _apply_context_budget(contexts, max_context_chars)
    checked = bool(diag.get("relevance_checked"))
    return {"schema_version": "1",
            "query": query, "diagnostics": diag,
            # 三态：True 判过且不足 / False 判过且足够 / None 没判过（见 docstring）
            "insufficient": (bool(diag.get("insufficient")) if checked else None),
            "relevance_checked": checked,
            "context_chars": chars,
            "max_context_chars": max_context_chars, "contexts": contexts}


def _qnorm_hashes(con, qids: list[int]) -> dict[int, str]:
    if not qids:
        return {}
    try:
        rows = con.execute(
            "SELECT qid, q_norm_hash FROM questions WHERE qid IN (%s)"
            % ",".join("?" for _ in qids), qids).fetchall()
        return {int(r["qid"]): (r["q_norm_hash"] or "") for r in rows}
    except Exception:  # noqa: BLE001 —— 旧测试库/旧库没有 q_norm_hash 列
        return {}


def _answer_sources(con, qids: list[int]) -> dict[int, str]:
    """`qid → answer_source`（`llm` = 本地模型补答）。

    单独查而不是并进 `_SELECT`：老库/测试夹具还没有这一列，并进主查询会让所有检索路径
    一起炸；这里缺列就退化成"全都不知道出处"（空串），检索本身不受影响。
    """
    if not qids:
        return {}
    try:
        rows = con.execute(
            "SELECT qid, COALESCE(answer_source,'') FROM questions WHERE qid IN (%s)"
            % ",".join("?" for _ in qids), qids).fetchall()
        return {int(r[0]): str(r[1] or "") for r in rows}
    except sqlite3.OperationalError as ex:
        # 只有"缺这一列"才降级成"不知道出处"；锁冲突、表不存在等一定要抛出去——
        # 统统吞成空串会把 schema 漂移伪装成"这些题都是源文档答案"。
        if "answer_source" not in str(ex):
            raise
        return {}


def _exact_key(row: dict) -> str:
    topic = str(row.get("topic") or "")
    h = (row.get("_qnorm_hash") or "").strip()
    if h:
        return f"h:{h}|{topic}"
    text = re.sub(r"\s+", "", (row.get("q_text") or "")).lower()
    return f"t:{text}|{topic}"


def _source_values(row: dict) -> list[str]:
    out = []
    for s in (row.get("source"), row.get("source_path"), *(row.get("_sources") or [])):
        if s and str(s) not in out:
            out.append(str(s))
    return out


def _merge_sources(rep: dict, row: dict) -> None:
    rep["_sources"] = _source_values(rep) + [s for s in _source_values(row)
                                             if s not in _source_values(rep)]
    rep["_duplicates"] = int(rep.get("_duplicates", 1)) + int(row.get("_duplicates", 1))


def _dedupe_exact(rows: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    out: list[dict] = []
    for row in rows:
        key = _exact_key(row)
        if key in seen:
            _merge_sources(seen[key], row)
            continue
        row["_duplicates"] = 1
        seen[key] = row
        out.append(row)
    return out


def _canonical_ids(con, rows: list[dict]) -> dict[str, str]:
    """q_key → canonical_id。

    评审 M10 两处：① `canonical_dependents` 只在 `canonical_id` 上有索引，按 `q_key` 查是
    全表扫（每次 `rag_contexts` 都扫一遍）——迁移 022 已补 `idx_cd_qkey`；② 同一 `q_key`
    在表里可以挂到多个簇（PK 是 `(canonical_id, q_key)`），原实现用 dict 推导"后者覆盖
    前者"，取到哪条取决于 SQLite 返回顺序——现在显式 `ORDER BY canonical_id` 并保留
    字典序最小的那个，同一份库每次结果一致。
    """
    keys = sorted({str(r.get("q_key") or "") for r in rows if r.get("q_key")})
    if not keys:
        return {}
    try:
        q = ("SELECT q_key, canonical_id FROM canonical_dependents "
             "WHERE q_key IN (%s) ORDER BY canonical_id" % ",".join("?" for _ in keys))
        out: dict[str, str] = {}
        for r in con.execute(q, keys).fetchall():
            out.setdefault(str(r["q_key"]), str(r["canonical_id"]))
        return out
    except Exception:  # noqa: BLE001 —— 旧库/测试库没有簇表
        return {}


def _answer_ratio(a: str, b: str) -> float:
    import difflib
    return difflib.SequenceMatcher(None, re.sub(r"\s+", "", a),
                                   re.sub(r"\s+", "", b)).ratio()


def _dedupe_clusters(con, rows: list[dict]) -> list[dict]:
    canon = _canonical_ids(con, rows)
    out: list[dict] = []
    groups: dict[str, list[dict]] = {}
    for row in rows:
        cid = canon.get(str(row.get("q_key") or ""))
        if not cid:
            out.append(row)
            continue
        group = groups.setdefault(cid, [])
        # 不同主题不得因聚类被合并；主题不同直接保留。
        if group and row.get("topic") != group[0].get("topic"):
            out.append(row)
            continue
        if not group:
            group.append(row)
            out.append(row)
        elif len(group) == 1 and _answer_ratio(
                group[0].get("a_text") or "", row.get("a_text") or "") < 0.55:
            group.append(row)          # 答案明显不同：最多保留两个有价值变体
            out.append(row)
        else:
            _merge_sources(group[0], row)
    return out


def _context_of(row: dict, a_max: int) -> dict:
    sources = _source_values(row)
    # 空白答案（`"\n\n"`、纯空格）在库里 `a_text` 非空，`strip()` 之后才是空。上游若直接看
    # 字符串非空，就会把"这题没有答案"当成"有答案但很短"，把空壳塞进 prompt、
    # 或者对用户渲染一个空的答案块。这里统一 strip 后给出 `has_answer`，
    # 让消费方按它分流，而不是各自猜（与 G10 / `answer_state` 同一口径）。
    answer = (row.get("a_text") or "").strip()
    return {
        "qid": row["qid"], "q_key": row.get("q_key"),
        "doc_hash": row.get("doc_hash"),
        "question": (row.get("q_text") or "")[:300],
        # a_max<=0：不截断（/answer 路径要完整答案，预算在 rerank 后按 token 做）
        "answer": answer if a_max <= 0 else answer[:a_max],
        "has_answer": bool(answer),
        # 答案出处：`llm` = 本地模型补答（2026-12-15 起随库发布）。补答不做事实性保证，
        # 消费方要能对它降权/加"机器生成"标注，而不是与源文档答案混为一谈。
        "answer_source": row.get("answer_source") or "",
        "source": sources[0] if sources else None,
        # 评审 T53：`_SELECT` 特意区分 source=COALESCE(d.file_name, md_rel) 与 source_path=md_rel，
        # 原实现两个字段都取 sources[0]，RAG 消费方拿到的 source_path 是源文件名、定位不到原文 md。
        "source_path": row.get("source_path") or (sources[0] if sources else None),
        "sources": sources,
        "topic": row.get("topic"), "qtype": row.get("qtype"),
        "difficulty": row.get("difficulty"), "tags": row.get("tags_json"),
        "position": row.get("position"), "quality": row.get("quality"),
        "duplicates": int(row.get("_duplicates", 1)),
    }


def _apply_context_budget(contexts: list[dict], budget: int) -> tuple[list[dict], int]:
    """按排序分配全局预算：先保证短答案，再把剩余预算给靠前的长答案。"""
    if not contexts:
        return [], 0
    if budget <= 0:
        return [], 0
    mins = []
    for c in contexts:
        q_len, a_len = len(c["question"]), len(c["answer"])
        mins.append(q_len + min(a_len, 120))
    selected: list[dict] = []
    used = 0
    for c, need in zip(contexts, mins):
        if used + need > budget:
            continue                      # 跳过放不下的；后面更短的仍有机会
        selected.append(c)
        used += need
    if not selected:
        return [], 0
    # 先把所有入选条目压到最小保留长度，再把剩余预算按排序追加给靠前条目。
    full = {id(c): c["answer"] for c in selected}
    for c in selected:
        c["answer"] = full[id(c)][:120]
        c["chars"] = len(c["question"]) + len(c["answer"])
    remaining = budget - sum(c["chars"] for c in selected)
    for c in selected:
        original = full[id(c)]
        add = min(max(0, len(original) - 120), remaining)
        if add:
            c["answer"] = original[:120 + add]
            c["chars"] = len(c["question"]) + len(c["answer"])
            remaining -= add
    return selected, sum(c["chars"] for c in selected)


def _append_query_log(path: Path, query: str, mode: str, fmt: str, out: dict) -> None:
    """本地查询日志（JSONL）：记录真实检索请求与命中 qid，供金标回流/失败分析；写失败不影响检索输出。"""
    if fmt == "rag":
        qids = [c.get("qid") for c in (out.get("contexts") or []) if c.get("qid") is not None]
        hits = len(out.get("contexts") or [])
    else:
        qids = [r.get("qid") for r in (out.get("rows") or []) if r.get("qid") is not None]
        hits = int(out.get("hits", len(qids)))
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
           "query": query, "mode": mode, "format": fmt, "hits": hits, "qids": qids}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _log_query(args, query: str, out: dict) -> None:
    if args.no_query_log:
        return
    log_path = Path(args.query_log) if args.query_log else Path(args.db).parent / "query_log.jsonl"
    _append_query_log(log_path, query, args.mode, args.format, out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="面经混合检索")
    ap.add_argument("query", nargs="+")
    ap.add_argument("--mode", choices=["kw", "vec", "hybrid"], default="hybrid",
                    help="kw=纯关键词（**无相关性下限**，不做弃答判定）；hybrid=默认，带相关性下限")
    ap.add_argument("--topic", default=None)
    ap.add_argument("--qtype", default=None,
                    help="题型硬过滤（标注准确率约 0.75，会漏掉正确题；优先用 --prefer-qtype）")
    ap.add_argument("--difficulty", type=int, default=None,
                    help="1-5 难度等值硬过滤（标注准确率约 0.75；优先用 --prefer-difficulty）")
    ap.add_argument("--prefer-qtype", default=None,
                    help="题型偏好：命中的行提权，不剔除其它题（hybrid/kw 生效）")
    ap.add_argument("--prefer-difficulty", type=int, default=None,
                    help="难度偏好：命中的行提权，不剔除其它题（hybrid/kw 生效）")
    ap.add_argument("--position", default=None, help="岗位（position JSON 数组任一命中）")
    ap.add_argument("--quality", default=None,
                    help="质量标记（quality JSON 数组任一命中）；字段未回填时会直接报错")
    ap.add_argument("--tag", action="append", default=None,
                    help="标签，可重复；多个 tag 为 AND（题必须同时带这些标签）")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--max-context-chars", default="6000",
                    help="rag 格式的全局字符预算；none=不做字符预算（/answer 路径，预算归下游按 token 做）")
    ap.add_argument("--max-answer-chars", type=int, default=800,
                    help="rag 格式单条答案截断上限；0=不截断（question 仍截 300）")
    ap.add_argument("--format", choices=["json", "rag"], default="json",
                    help="rag=面向 LLM 管线的 contexts 结构（hybrid）")
    ap.add_argument("--relevance-floor", type=float, default=RELEVANCE_FLOOR,
                    help=f"向量最近距离高于此值即弃答（默认 {RELEVANCE_FLOOR}，换模型需重标定）")
    ap.add_argument("--no-relevance-floor", action="store_true",
                    help="关闭弃答（域外问题也会返回结果）")
    ap.add_argument("--db", default=str(OUT_DB))
    ap.add_argument("--query-log", default=None,
                    help="本地查询日志 JSONL（缺省写到 --db 同目录 query_log.jsonl）")
    ap.add_argument("--no-query-log", action="store_true", help="关闭本地查询日志")
    args = ap.parse_args(argv)
    query = " ".join(args.query)
    con = _con(Path(args.db))
    extra = dict(difficulty=args.difficulty, position=args.position,
                 quality=args.quality, tags=args.tag)
    prefer = dict(prefer_qtype=args.prefer_qtype, prefer_difficulty=args.prefer_difficulty)
    floor = None if args.no_relevance_floor else args.relevance_floor
    try:
        if args.format == "rag":
            raw_budget = str(args.max_context_chars).strip().lower()
            if raw_budget == "none":
                budget = None
            else:
                try:
                    budget = int(raw_budget)
                except ValueError:
                    con.close()
                    print(json.dumps({"err": f"--max-context-chars 非法: {args.max_context_chars!r}（整数或 none）"},
                                     ensure_ascii=False))
                    return 2
                if budget < 0:
                    con.close()
                    print(json.dumps({"err": "--max-context-chars 不能为负"}, ensure_ascii=False))
                    return 2
            if args.max_answer_chars < 0:
                con.close()
                print(json.dumps({"err": "--max-answer-chars 不能为负"}, ensure_ascii=False))
                return 2
            out = rag_contexts(con, query, args.limit, args.topic, args.qtype,
                               relevance_floor=floor, a_max=args.max_answer_chars,
                               max_context_chars=budget, **extra, **prefer)
            con.close()
            _log_query(args, query, out)
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0
        diag: dict = {}
        if args.mode == "kw":
            rows = keyword_search(con, query, args.limit, args.topic, args.qtype, **extra)
            if args.prefer_qtype is not None or args.prefer_difficulty is not None:
                by = {r["qid"]: r for r in rows}
                rows = [by[qid] for qid, _s in _apply_preference(
                    [(r["qid"], 0.0) for r in rows], by,
                    args.prefer_qtype, args.prefer_difficulty)]
        elif args.mode == "vec":
            if not has_vec_table(con):
                print(json.dumps({"err": "vec_questions 不存在，先跑 python -m mianjing_kb.embed_questions"},
                                 ensure_ascii=False))
                return 2
            try:
                rows = vector_search(con, query, args.limit, args.topic, args.qtype, **extra)
            except VectorUnavailable as ex:
                con.close()
                print(json.dumps({"err": str(ex), "hint": "用 --mode kw 或修复向量模型"},
                                 ensure_ascii=False))
                return 2
        else:
            rows = hybrid_search(con, query, args.limit, args.topic, args.qtype,
                                 diagnostics=diag, relevance_floor=floor, **extra, **prefer)
    except FilterUnavailable as ex:
        con.close()
        print(json.dumps({"err": str(ex)}, ensure_ascii=False))
        return 2
    con.close()
    for r in rows:
        r["q_text"] = r["q_text"][:80]
        r["a_text"] = (r.get("a_text") or "")[:200]
        # 去重内部字段（_qnorm_hash / _duplicates）只给库内去重用，不进 CLI JSON。
        # 库函数返回值保留它们（rag 管线与测试依赖），只在输出边界剔除。
        for k in [k for k in r if k.startswith("_")]:
            r.pop(k)
    out = {"query": query, "mode": args.mode, "hits": len(rows), "rows": rows}
    if args.mode == "hybrid":
        out["diagnostics"] = diag
    elif args.mode == "kw":
        # 纯 kw 没有任何相关性下限（bm25 跨查询不可比），如实标注"没判过"
        out["relevance_checked"] = False
    _log_query(args, query, out)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
