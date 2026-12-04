# -*- coding: utf-8 -*-
"""cluster：题级吸附（P0-1）+ 99 区可删 gate。

取题口径与生产链路一致（2026-12-05，B4-a）：`extract.text_of` → `chunker.chunk_v2`
→ `clean_question_text` → `normalize`，按归一题干去重、截断、按 seq 排序，与
`extract._rows_from_text` 在**单件切题层面**逐条对齐（池题集来源仍不同源，见 docs/15 §2.4）。
旧口径（`split_qa` + `clean_question`）只认出生产题集的约 40%、答案块覆盖仅 5%，
跨库答案覆盖判定基本失效；删除闸门不能建立在与落库不同的切题语义上。

方案 v2-R2 阈值：
  - 归一化后 2-gram Jaccard >= 0.92（或精确同文）→ 强并（auto）
  - 0.85 <= Jaccard < 0.92 → 待人工（pending，不并簇，只记录）
  - SimHash(64bit) 8×8bit 分带 LSH 出候选，Jaccard 复核（复用 question_freq 原语）

99 区判定（每件三态）：
  strong  — 该件任一题与库内题强并同簇 / 精确同文 → 可删
  manual  — 仅存在 0.85~0.92 的待人工对 → 等人工
  none    — 无任何匹配 → 保留（可能是书/讲义等非题库件，题目层对不上不代表内容无副本）

产物（build/）：
  cluster_result.json       统计 + 簇明细（>=2 成员）+ 99 区逐件判定
  cluster_pending.csv       待人工对（0.85~0.92）
  cluster_sample50.md       强簇抽样 50 个，供人工核准确率

用法：
    python -m mianjing_kb.cluster                 # 全量
    python -m mianjing_kb.cluster --limit 20      # 只抽前 20 件（调试）
    python -m mianjing_kb.cluster --no-cache      # 忽略缓存重抽

缓存：build/cluster_text_cache.json，键 = 版本 + 路径 + size + mtime + 内容 sha256；改文件自动失效。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mianjing_kb.kb import config, csvsafe, paths  # noqa: E402
from mianjing_kb.kb.qtext import clean_question_text  # noqa: E402
from mianjing_kb.chunker import chunk_v2  # noqa: E402
from mianjing_kb.extract import A_TEXT_MAX, MIN_NORM, Q_TEXT_MAX, text_of  # noqa: E402
from mianjing_kb.question_freq import (DSU, close_word, grams, hamming,  # noqa: E402
                           jaccard, normalize, simhash)

ANSWER_AGREE = 0.45      # 答案块 Jaccard 低于此值 → 视为"同题不同答"，不许自动删
# 99 答案的 2-gram 被池答案包含的比例下限。Jaccard 对称，池答案更长时 99 多出一整段独有
# 内容仍能 >= ANSWER_AGREE，删除会丢内容；包含率是单向的，专治这个方向。
# 阈值按干净文本的一阶语义取：完全相同 / 99 是池的子集 = 1.0，轻度改写 ≈ 0.86，
# 多出一句独有内容 ≈ 0.67 —— 0.80 落在"改写仍可删"与"多一句就拦"之间。
# 真实语料无法用来标定：实测 2026-12-05 全量 46 对直接配对里，cont<0.85 的 36 对全是同一份
# 文档的不同乱码版本（见 docs/15 §2.4「阈值标定状态」），其包含率低是乱码噪声不是内容差异。
ANSWER_CONTAIN = 0.80

DOC_EXTS = {".pdf", ".docx", ".doc", ".md", ".txt"}
# chunker/切题口径变更必须让旧缓存整体失效；key 前缀版本号，避免 v1 的块被 v2 复用。
# 2026-12-05：取题改走生产链路（text_of → chunk_v2），缓存值语义与旧 split_qa 口径不兼容
# （questions 元素由 [q, a] 变为 [q, a, seq]，且切题语义整体不同）。
CACHE_VERSION = "v3-2026-12-05-prod"

POOL_TOPS = ["01-Java基础", "02-Java进阶", "03-数据库", "04-前端", "05-大数据",
             "06-云计算与运维", "07-中间件与分布式", "08-计算机网络与操作系统",
             "09-算法与数据结构", "10-软技能与职业", "11-面经与真题", "12-综合题库",
             "13-操作系统", "14-数据库专题", "15-网络专题", "16-JVM专题",
             "17-并发编程", "18-Spring生态", "19-其他专题", "31-收件箱"]
DIR99 = "99-重复文件待删"
DIR20 = "20-题库MD"


def iter_docs(root: Path, md_only: bool = False):
    if not root.exists():
        return
    suffixes = (".md",) if md_only else tuple(DOC_EXTS)
    # 统一走 paths.walk_files：junction/软链目录剪枝，语料外文件不进切题与统计
    for p in paths.walk_files(root, suffixes):
        if p.name.startswith("~$"):
            continue          # Word 锁文件不是文档
        yield p


class TextCache:
    """切题结果缓存：键 (version, path, size, mtime, sha256)，值 = {questions, text_chars}。

    #10：键含内容哈希——同尺寸同 mtime 的换件（mtime 可被伪造/恢复）不得复用旧抽取。
    哈希在 get 时算一次并随键返回，put 复用同键，避免双重读取。
    """

    def __init__(self, path: Path, enabled: bool = True):
        self.path = path
        self.enabled = enabled
        self.data: dict = {}
        if enabled and path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    def get(self, p: Path):
        import hashlib
        try:
            st = p.stat()
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            digest = h.hexdigest()
        except OSError:
            # 键算不出来（文件已删/无权限）就不给键：调用方拿不到键时不得 put，
            # 否则会以 False 为键写进缓存，污染整个缓存文件。
            return None, None
        key = f"{CACHE_VERSION}|{p}|{st.st_size}|{int(st.st_mtime)}|{digest}"
        return self.data.get(key), key

    def put(self, key: str, payload: dict):
        self.data[key] = payload

    def save(self):
        if not self.enabled:
            return              # --no-cache 只读旧缓存，不得把缓存文件清空
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)       # 原子替换，进程被杀不会留下半个缓存


def collect_questions(paths, cache: TextCache, stats: defaultdict, limit: int = 0):
    """返回 (items, doc_stats)。

    items = [(question_norm, question_raw, doc_rel, answer_norm)]；
    doc_stats[rel] = {text_chars, q_chars, n_q} 用于逐件文本覆盖率（不能只看全局）。

    取题口径与生产链路逐条对齐：`extract.text_of` → `chunker.chunk_v2` →
    `clean_question_text` → `normalize`，同题去重保留答案最长的一条（并列取先出现的
    seq），最终按 seq 排序，题干/答案按 `extract.Q_TEXT_MAX` / `extract.A_TEXT_MAX`
    截断且**去重比较的是截断后的长度**——这四项与 `extract._rows_from_text` 落库逐条
    一致，任一项漂移都会让删除闸门看到与落库不同的题集或答案集。
    旧口径（`split_qa` + `clean_question` + 硬编码 80 字符下限）在 2026-12-05 实测只认出
    生产题集的约 40%，答案块覆盖仅 5%，跨库答案覆盖判定失效；删除闸门不能建立在与落库
    不同的切题语义上。

    抽取失败（`text_of` 返回 None 或 `chunk_v2` 抛异常）**不写缓存**，下次会重试；
    避免 Word COM 一次失败被 [] 永久钉死。缓存值格式不符（questions 元素不是
    [q, a, seq]）按未命中处理重新抽取——静默跳过残缺条目会少算题，可能让
    `unmatched_distinct` 归零而误开删除闸门。
    """
    out = []
    doc_stats: dict[str, dict] = {}
    n = 0
    for p in paths:
        if limit and n >= limit:
            break
        rel = str(p.relative_to(config.CORPUS_ROOT)) if config.CORPUS_ROOT in p.parents else str(p)
        cached, key = cache.get(p)
        text_chars = 0
        qs = None
        if isinstance(cached, dict) and all(isinstance(x, list) and len(x) == 3
                                            for x in cached.get("questions", [])):
            qs = cached["questions"]
            text_chars = int(cached.get("text_chars") or 0)
            stats["cache_hit"] += 1
        if qs is None:
            text = text_of(p)
            if text is None:
                stats["error"] += 1
                print(f"[warn] 抽取失败 {rel}", file=sys.stderr)
                continue              # 不缓存失败结果，下一轮重试
            text_chars = len(text)
            try:
                items_v2 = chunk_v2(text)["items"] if text else []
            except Exception as ex:  # noqa: BLE001 —— 单件切题异常不拖垮整轮
                stats["error"] += 1
                print(f"[warn] 切题失败 {rel}: {type(ex).__name__}: {ex}", file=sys.stderr)
                continue
            qs = [[it["q"], it["a"], it["seq"]] for it in items_v2]
            if key:
                cache.put(key, {"questions": qs, "text_chars": text_chars})
        stats["docs"] += 1
        q_chars = 0
        # nq -> (显示题干, 归一答案, 截断后答案长度, seq)
        keep: dict[str, tuple[str, str, int, int]] = {}
        for q, a, seq in qs:
            raw_full = clean_question_text(q)
            nq = normalize(raw_full)
            if len(nq) < MIN_NORM:
                stats["dropped_short_norm"] += 1
                continue
            raw = raw_full[:Q_TEXT_MAX]
            ans = (a or "")[:A_TEXT_MAX]
            old = keep.get(nq)
            if old is None:
                keep[nq] = (raw, normalize(ans) if ans else "", len(ans), seq)
            else:
                stats["dropped_dup_qkey"] += 1
                if len(ans) > old[2]:
                    keep[nq] = (raw, normalize(ans) if ans else "", len(ans), seq)
        for nq, (raw, ans_norm, _len, _seq) in sorted(keep.items(), key=lambda kv: kv[1][3]):
            q_chars += len(raw)
            out.append((nq, raw, rel, ans_norm))
        n_q = len(keep)
        stats["questions"] += n_q
        doc_stats[rel] = {"text_chars": text_chars, "q_chars": q_chars, "n_q": n_q}
        n += 1
    return out, doc_stats


def _answer_containment(ans99: str, anspool: str) -> float:
    """99 答案的 2-gram 有多大比例落在池答案里（单向，与 Jaccard 的对称性互补）。"""
    g99 = grams(ans99)
    if not g99:
        # grams 只对空串返回空集，而唯一调用点已保证 len(ans99) >= 8，到不了这里；
        # 留着是为了直接调用时不除零，1.0 与 _pool_answer_covers「99 无答案无丢失风险」同义。
        return 1.0
    return len(g99 & grams(anspool)) / len(g99)


def _pool_answer_covers(ans99: str, anspool: str) -> bool:
    """资源池答案能否覆盖 99 区答案（删除方向的单向校验）。

    99 有实质答案而资源池没有（标记识别失败/资源池缺答案）→ 不能覆盖，视为冲突；
    两边都有答案才比相似度。99 本身没有答案时没有"丢失答案"的风险，返回 True。
    #12：短答案（<8 归一字符）不再无条件放行——非空短答案也是实质内容，
    资源池缺答案或答案不同时同样判冲突（"线程不安全"这类短答会被旧闸漏掉）。

    B4-d：长答案除 Jaccard 外还要过包含率——99 答案里池答案没有的 2-gram 超过
    1-ANSWER_CONTAIN 就说明 99 有独有内容，删掉会丢。两条判据是 AND，只收紧不放宽。
    """
    if not ans99:
        return True
    if not anspool:
        return False
    if len(ans99) < 8 or len(anspool) < 8:
        # 短答案按包含/相等判：资源池答案须包含 99 短答或与之相等
        return ans99 == anspool or ans99 in anspool
    return (jaccard(grams(ans99), grams(anspool)) >= ANSWER_AGREE
            and _answer_containment(ans99, anspool) >= ANSWER_CONTAIN)


def _answer_conflict(ans99: str, anspool: str) -> bool:
    return not _pool_answer_covers(ans99, anspool)


def build_clusters(items, auto: float, manual: float, answers=None):
    """items = [(norm, simhash, rel)] → (dsu, pending_pairs, strong_pairs, conflicts)。

    强并条件：精确同文 或 (LSH 候选 & 汉明<=24 & Jaccard>=auto)。
    0.85<=J<0.92 只记 pending，不 union。
    conflicts：被强并但**答案不同**的对。**本函数返回值里的 conflicts 不参与 99 区判定**——
    main 只用 direct_pool_matches 的逐题结论（那里 99↔池 方向正确），这个列表目前只被
    tests/test_cluster.py 的结构断言读取。方向也不可靠：池题索引在前、check_answers 按
    a<b 调用，所以 99↔池 对在这里是反着比的（B4-d 引入非对称包含率后更明显）。
    答案块由 chunk_v2 按题块结构给出；整篇无答案的题单答案为空，冲突检查对这类题不生效，
    结果里的 answer_coverage 就是这条判据的覆盖率，低于 30% 会告警，此时 strong 需人工复核。
    """
    hashes = [simhash(t) for t, _, _ in items]
    gsets = [grams(t) for t, _, _ in items]
    dsu = DSU(len(items))
    buckets = defaultdict(list)
    for idx, h in enumerate(hashes):
        for band in range(8):                      # 8×8bit 分带：比 4×16 召回高（差 6 位的近重复对也能撞带）
            buckets[(band, (h >> (band * 8)) & 0xFF)].append(idx)
    pending, strong, conflicts = [], [], []
    seen_pair = set()
    conflict_seen = set()

    def check_answers(a: int, b: int) -> None:
        pk = (min(a, b), max(a, b))
        if pk in conflict_seen:
            return
        if answers and _answer_conflict(answers[a], answers[b]):
            conflict_seen.add(pk)
            # R6-41：对可能是 池-池 / 99-99 / 99-池 任意组合，pool_idx/q99_idx 标签不成立
            conflicts.append({"idx_a": pk[0], "idx_b": pk[1],
                              "rel_a": items[pk[0]][2], "rel_b": items[pk[1]][2],
                              "q": items[pk[0]][0][:120]})

    for cands in buckets.values():
        if len(cands) < 2:
            continue
        for i in range(len(cands)):
            for j in range(i + 1, len(cands)):
                a, b = cands[i], cands[j]
                pk = (min(a, b), max(a, b))
                if pk in seen_pair or dsu.find(a) == dsu.find(b):
                    continue
                seen_pair.add(pk)
                if hamming(hashes[a], hashes[b]) > 24:
                    continue
                jac = jaccard(gsets[a], gsets[b])
                if jac >= auto:
                    dsu.union(a, b)
                    strong.append((a, b, round(jac, 4)))
                    check_answers(a, b)
                elif jac >= manual:
                    pending.append((a, b, round(jac, 4)))
    # 精确同文强并（不同措辞归一后撞车）
    exact = defaultdict(list)
    for i, (t, _, _) in enumerate(items):
        exact[t].append(i)
    for idxs in exact.values():
        for k in idxs[1:]:
            dsu.union(idxs[0], k)
            strong.append((idxs[0], k, 1.0))
            check_answers(idxs[0], k)
    return dsu, pending, strong, conflicts


MIN_MATCH_RATIO = 0.90       # 99 件强判：直接匹配题占比下限
MIN_TEXT_COVERAGE = 0.10     # 题块字符 / 原文可见字符；过低说明切题没覆盖正文
POOL_OK_STATUSES = {"classified", "processing", "processed"}
POOL_BAD_GATES = {"garbled", "empty_docx"}
LSH_MAX_HAMMING = 12         # J>=0.92 的 SimHash 通常只差 3~6 位；24 太松，候选爆炸


def load_pool_status() -> dict[str, dict]:
    """资源池文件的账本状态：源 rel 与 20-题库MD 的 md_rel 都映射到源记录。

    只有 processed/classified/processing 且 gate 不是乱码/空文档的样本，才有资格作为
    "可删见证"；rejected/superseded/quarantined 的池样本一律不能支撑删除。
    #11：同时带上源件完整 sha256，direct_pool_matches 用当前文件字节复验——
    路径型状态不得为换件后的内容背书。
    """
    db = Path(config.DB_PATH)
    if not db.exists():
        return {}
    import sqlite3
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    by_rel: dict[str, dict] = {}
    status_of = {r["doc_hash"]: {"status": r["status"], "gate": r["gate_result"],
                                 "sha256": r["sha256"], "src_path": r["src_path"]}
                 for r in conn.execute(
                     "SELECT doc_hash, status, gate_result, sha256, src_path FROM source_documents")}
    for r in conn.execute(
            "SELECT dir_path, file_name, status, gate_result, sha256, src_path FROM source_documents"):
        rel = f"{r['dir_path']}/{r['file_name']}" if r["dir_path"] else r["file_name"]
        by_rel[rel.replace("\\", "/")] = {"status": r["status"], "gate": r["gate_result"],
                                          "sha256": r["sha256"], "src_path": r["src_path"]}
    try:
        for r in conn.execute("SELECT doc_hash, md_rel FROM document_products"):
            src = status_of.get(r["doc_hash"])
            if not src or not r["md_rel"]:
                continue
            md_rel = f"{DIR20}/{r['md_rel'].replace(chr(92), '/')}"
            by_rel[md_rel] = {"status": src["status"], "gate": src["gate"],
                              "sha256": src["sha256"], "src_path": src["src_path"],
                              "md_rel": r["md_rel"]}
    except sqlite3.OperationalError:
        pass
    conn.close()
    return by_rel


def pool_status_ok(info: dict | None) -> bool:
    return bool(info) and info.get("status") in POOL_OK_STATUSES \
        and (info.get("gate") or "") not in POOL_BAD_GATES


def _witness_content_ok(info: dict | None, pool_path: Path) -> bool:
    """#11：见证文件当前字节须与台账登记的完整 sha256 一致。

    台账无 sha256（历史行）时退回旧行为（只信状态）；有登记则必须复验，
    换件/改写后的池文件不得继续当"可删见证"。
    R6-6（2026-11-30 审核）：md 产物（info 带 md_rel）登记的是**源件** sha256，
    拿 md 字节复验必然 mismatch、见证被系统性判 invalid——md 分支跳过字节比对，
    内容新鲜度由 gate md_hash（#27）负责。
    """
    if not info or not info.get("sha256"):
        return True
    if info.get("md_rel"):
        return True                             # md 见证：登记口径是源件 sha，不对 md 字节复验
    import hashlib
    try:
        h = hashlib.sha256()
        with open(pool_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest() == info["sha256"]
    except OSError:
        return False


def direct_pool_matches(items, n_pool: int, answers, pool_status: dict,
                        auto: float, manual: float) -> dict[int, dict]:
    """每条 99 题直接和资源池题比对（不走 single-linkage 传递闭包）。

    返回 {q99_idx: {"strong": [...], "pending": [...], "invalid": [...], "conflict": [...]}}；
    strong 里每一项都带 direct Jaccard，且池样本状态合法。
    """
    hashes = [simhash(t) for t, _, _ in items]
    gsets = [grams(t) for t, _, _ in items]
    buckets = defaultdict(list)
    exact = defaultdict(list)
    for i in range(n_pool):
        exact[items[i][0]].append(i)
        for band in range(8):
            buckets[(band, (hashes[i] >> (band * 8)) & 0xFF)].append(i)
    out: dict[int, dict] = {}
    for i in range(n_pool, len(items)):
        cands = set(exact.get(items[i][0], []))
        for band in range(8):
            cands.update(buckets.get((band, (hashes[i] >> (band * 8)) & 0xFF), []))
        rec = {"strong": [], "pending": [], "invalid": [], "conflict": []}
        for p in sorted(cands):
            if hamming(hashes[i], hashes[p]) > LSH_MAX_HAMMING:
                continue
            jac = jaccard(gsets[i], gsets[p])
            if jac >= auto:
                rel_p = items[p][2].replace(chr(92), "/")
                info = pool_status.get(rel_p)
                if not pool_status_ok(info):
                    rec["invalid"].append({"pool_idx": p, "jac": round(jac, 4)})
                elif not _witness_content_ok(info, config.CORPUS_ROOT / rel_p):
                    # #11：台账状态合法但当前字节与登记 sha256 不符 → 见证不可信
                    rec["invalid"].append({"pool_idx": p, "jac": round(jac, 4),
                                           "why": "witness_content_mismatch"})
                elif _answer_conflict(answers[i], answers[p]):
                    rec["conflict"].append({"pool_idx": p, "jac": round(jac, 4)})
                else:
                    rec["strong"].append({"pool_idx": p, "jac": round(jac, 4)})
            elif jac >= manual:
                rec["pending"].append({"pool_idx": p, "jac": round(jac, 4)})
        out[i] = rec
    return out
def lsh_recall_estimate(items, n_pool: int, auto: float, sample: int = 50, seed: int = 42) -> dict:
    """抽样暴力比对，估算 LSH 候选对"直接 Jaccard≥auto"真匹配的召回率。

    只诊断、不改判定：漏召回在 gate 里表现为 none/manual（不删），不会误删。
    """
    if n_pool <= 0 or len(items) <= n_pool or sample <= 0:
        return {"sampled": 0, "note": "没有 99 区题或样本为 0"}
    hashes = [simhash(t) for t, _, _ in items]
    gsets = [grams(t) for t, _, _ in items]
    buckets = defaultdict(set)
    for i in range(n_pool):
        for band in range(8):
            buckets[(band, (hashes[i] >> (band * 8)) & 0xFF)].add(i)
    rng = random.Random(seed)
    idxs = rng.sample(range(n_pool, len(items)), min(sample, len(items) - n_pool))
    truth_pairs = recalled = 0
    sampled_with_truth = 0
    for i in idxs:
        truth = {p for p in range(n_pool)
                 if jaccard(gsets[i], gsets[p]) >= auto}
        if not truth:
            continue
        sampled_with_truth += 1
        cands = set()
        for band in range(8):
            cands |= buckets.get((band, (hashes[i] >> (band * 8)) & 0xFF), set())
        truth_pairs += len(truth)
        recalled += len(truth & cands)
    return {
        "sampled": len(idxs), "with_truth": sampled_with_truth,
        "truth_pairs": truth_pairs, "recalled": recalled,
        "recall": round(recalled / truth_pairs, 4) if truth_pairs else None,
        "note": "候选召回；最终判定仍要求直接 Jaccard≥auto，漏召回只会落到 none/manual",
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="题级吸附 + 99 区 gate")
    ap.add_argument("--auto", type=float, default=0.92, help="强并 Jaccard 阈值")
    ap.add_argument("--manual", type=float, default=0.85, help="待人工下限")
    ap.add_argument("--sample", type=int, default=50, help="强簇抽样数（人工核）")
    ap.add_argument("--limit", type=int, default=0,
                    help="每类最多处理 N 件（调试；结果标 complete=false，默认不覆盖全量结果）")
    ap.add_argument("--no-cache", action="store_true", help="忽略抽取缓存")
    ap.add_argument("--lsh-recall-sample", type=int, default=0,
                    help="抽样 N 条 99 题做暴力比对，只输出 LSH 候选召回率后退出")
    ap.add_argument("--out", default=None, help="结果路径（默认 build/cluster_result.json）")
    args = ap.parse_args(argv)
    out = Path(args.out) if args.out else config.BUILD_DIR / "cluster_result.json"
    if args.limit and not args.out:
        # 调试结果永远另写一份；即使全量结果不存在，也不占用正式文件名
        out = config.BUILD_DIR / f"cluster_result_limit{args.limit}.json"

    R = config.CORPUS_ROOT
    t0 = time.perf_counter()
    stats: defaultdict = defaultdict(int)

    pool_paths = [p for d in POOL_TOPS for p in iter_docs(R / d)]
    pool_paths += list(iter_docs(R / DIR20, md_only=True))
    docs99 = sorted(iter_docs(R / DIR99))

    cache = TextCache(config.BUILD_DIR / "cluster_text_cache.json", not args.no_cache)
    print(f"[pool] 库内 {len(pool_paths)} 件，99 区 {len(docs99)} 件", flush=True)
    try:
        pool_q, _pool_docs = collect_questions(pool_paths, cache, stats, args.limit)
        q99, q99_docs = collect_questions(docs99, cache, stats, args.limit)
    finally:
        close_word()        # 异常/中断也必须释放 Word COM
        cache.save()

    all_q = pool_q + q99
    items = [(t, simhash(t), rel) for (t, _q, rel, _a) in all_q]
    answers = [a for (_t, _q, _r, a) in all_q]
    # 答案覆盖率：没有答案块的题无法做"资源池答案是否覆盖 99 答案"判定，需逐件看
    answer_coverage = round(sum(1 for a in answers if a) / len(answers), 4) if answers else 0.0
    n_pool = len(pool_q)
    print(f"[items] 库内题 {n_pool}，99 区题 {len(q99)}，共 {len(items)}，"
          f"答案覆盖 {answer_coverage:.0%}", flush=True)
    if items and answer_coverage < 0.3:
        print("[warn] 答案块覆盖不足 30%：跨库答案覆盖判定基本失效，99 区 strong 结论需人工复核",
              file=sys.stderr)

    if args.lsh_recall_sample:
        print(json.dumps(lsh_recall_estimate(
            items, n_pool, args.auto, args.lsh_recall_sample), ensure_ascii=False, indent=1))
        return 0

    pool_status = load_pool_status()
    direct = direct_pool_matches(items, n_pool, answers, pool_status, args.auto, args.manual)
    dsu, pending, strong, conflicts = build_clusters(items, args.auto, args.manual, answers)

    groups = defaultdict(list)
    for i in range(len(items)):
        groups[dsu.find(i)].append(i)

    # 簇明细：只留 >=2 成员且含库内题的
    clusters_out = []
    for root, idxs in groups.items():
        if len(idxs) < 2:
            continue
        members = [{"rel": items[i][2], "q": items[i][0][:120],
                    "from99": i >= n_pool} for i in idxs]
        if all(m["from99"] for m in members):
            continue  # 99 区内部互抱，没有库内见证，不可删
        clusters_out.append({
            "size": len(idxs),
            "n99": sum(1 for m in members if m["from99"]),
            "members": members,
        })
    clusters_out.sort(key=lambda c: (-c["size"], -c["n99"]))

    # 99 区逐件判定：每条 99 题只认**直接** Jaccard>=auto 的池样本，且池样本状态合法；
    # 文件级再卡匹配占比、答案覆盖与文本覆盖，避免"一条命中、整份可删"。
    pending_by_99item: dict[str, list] = defaultdict(list)
    conflict_by_99item: dict[str, list] = defaultdict(list)
    answer_conflicts = []
    per_file: dict[str, dict] = defaultdict(
        lambda: {"total": 0, "matched": 0, "pending": 0, "none": 0,
                 "invalid": 0, "conflicts": 0, "answers": 0,
                 "distinct": set(), "distinct_matched": set()})
    for i in range(n_pool, len(items)):
        rel = items[i][2]
        rec = direct.get(i, {"strong": [], "pending": [], "invalid": [], "conflict": []})
        f = per_file[rel]
        f["total"] += 1
        # #8：重复题块不得撑高匹配占比——按归一题干去重统计 distinct 口径
        f["distinct"].add(items[i][0])
        if answers[i]:
            f["answers"] += 1
        if rec["conflict"]:
            f["conflicts"] += 1
            for m in rec["conflict"]:
                p = m["pool_idx"]
                record = {"pool_rel": items[p][2], "pool_rel_q": items[p][0][:120],
                          "q99": items[i][0][:120], "jac": m["jac"],
                          "why": "pool_answer_missing_or_differs"}
                conflict_by_99item[rel].append(record)
                answer_conflicts.append(record)
        elif rec["strong"]:
            f["matched"] += 1
            f["distinct_matched"].add(items[i][0])
        elif rec["invalid"]:
            f["invalid"] += 1
        elif rec["pending"]:
            f["pending"] += 1
            for m in rec["pending"]:
                p = m["pool_idx"]
                pending_by_99item[rel].append({
                    "pool_rel": items[p][2], "pool_rel_q": items[p][0][:120],
                    "q99": items[i][0][:120], "jac": m["jac"]})
        else:
            f["none"] += 1

    verdicts = []
    cnt = defaultdict(int)
    first_q99_by_rel: dict[str, int] = {}
    for i in range(n_pool, len(items)):
        first_q99_by_rel.setdefault(items[i][2], i)
    for p in docs99:
        rel = str(p.relative_to(config.CORPUS_ROOT)) if config.CORPUS_ROOT in p.parents else str(p)
        f = per_file.get(rel)
        info = q99_docs.get(rel) or {}
        if not f or f["total"] == 0:
            verdicts.append({"rel": rel, "verdict": "none", "cluster_size": 0,
                             "total_questions": 0, "matched": 0, "match_ratio": 0.0,
                             "pending": [], "answer_conflicts": [],
                             "reasons": ["no_questions"]})
            cnt["none"] += 1
            continue
        ratio = f["matched"] / f["total"]
        # #8：去重口径——重复题块撑高的占比不作数；有未匹配的独特题必须降档。
        # 注意：collect_questions 已按归一题干逐件去重，所以每件的 items 归一题干两两不同，
        # total == n_distinct、matched == n_distinct_matched 恒成立，match_ratio 与
        # distinct_match_ratio 是同一个数。真正兜住"重复题块撑高占比"的是 unmatched_distinct
        # （与占比无关），MIN_MATCH_RATIO 两条判据因此只是同一条件的两种写法。
        # 输出字段保留是为了不破坏 verdict_detail 的既有结构。
        n_distinct = len(f["distinct"])
        n_distinct_matched = len(f["distinct_matched"])
        distinct_ratio = n_distinct_matched / n_distinct if n_distinct else 0.0
        text_chars = info.get("text_chars") or 0
        text_cov = round((info.get("q_chars") or 0) / text_chars, 4) if text_chars else 0.0
        answer_cov = round(f["answers"] / f["total"], 4)
        reasons = []
        if ratio < MIN_MATCH_RATIO:
            reasons.append(f"match_ratio {ratio:.2f}<{MIN_MATCH_RATIO}")
        if distinct_ratio < MIN_MATCH_RATIO:
            reasons.append(f"distinct_match_ratio {distinct_ratio:.2f}<{MIN_MATCH_RATIO}")
        if n_distinct_matched < n_distinct:
            reasons.append(f"unmatched_distinct {n_distinct - n_distinct_matched}")
        if f["pending"]:
            reasons.append(f"pending {f['pending']}")
        if f["conflicts"]:
            reasons.append(f"answer_conflicts {f['conflicts']}")
        if f["invalid"]:
            reasons.append(f"pool_status_invalid {f['invalid']}")
        if f["answers"] == 0:
            reasons.append("no_answers")
        if text_cov < MIN_TEXT_COVERAGE:
            reasons.append(f"text_coverage {text_cov:.2f}<{MIN_TEXT_COVERAGE}")
        strong_ok = not reasons
        v = "strong" if strong_ok else ("manual" if f["matched"] or f["pending"]
                                        or f["conflicts"] or f["invalid"] else "none")
        verdicts.append({
            "rel": rel, "verdict": v,
            "cluster_size": (len(groups[dsu.find(first_q99_by_rel[rel])])
                             if rel in first_q99_by_rel else 0),
            "total_questions": f["total"], "matched": f["matched"],
            "match_ratio": round(ratio, 4), "answer_coverage": answer_cov,
            "distinct_questions": n_distinct, "distinct_matched": n_distinct_matched,
            "distinct_match_ratio": round(distinct_ratio, 4),
            "text_coverage": text_cov,
            "pending": pending_by_99item.get(rel, []),
            "answer_conflicts": conflict_by_99item.get(rel, []),
            "reasons": reasons,
        })
        cnt[v] += 1

    # 强簇抽样（人工核准确率）：必须含 99 区成员，纯资源池簇对删除闸门没有检验价值
    sample_pool = [c for c in clusters_out if c["n99"] > 0]
    sample = random.Random(42).sample(sample_pool, min(args.sample, len(sample_pool))) \
        if sample_pool else []

    result = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "complete": args.limit == 0 and stats["error"] == 0,
        "failed": stats["error"] > 0,
        "limit": args.limit,
        "errors": stats["error"],
        "thresholds": {"auto": args.auto, "manual": args.manual},
        "stats": {**stats, "pool_questions": n_pool, "q99_questions": len(q99),
                  "clusters_ge2_with_pool": len(clusters_out),
                  "answer_coverage": answer_coverage,
                  "direct_strong_pairs": sum(len(r["strong"]) for r in direct.values()),
                  "strong_pairs": len(strong), "pending_pairs": len(pending),
                  "answer_conflicts": len(answer_conflicts)},
        "verdict99": dict(cnt),
        "answer_conflicts": answer_conflicts,
        "verdict_detail": verdicts,
        "clusters_top": clusters_out[:300],
        "sample": sample,
    }
    if stats["error"] and not args.out:
        out = config.BUILD_DIR / "cluster_result_incomplete.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, out)       # 原子落盘：消费方不会读到半个 JSON

    suffix = (f"_limit{args.limit}" if args.limit
              else ("_incomplete" if stats["error"] else ""))
    pend_path = config.BUILD_DIR / f"cluster_pending{suffix}.csv"
    with pend_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["rel99", "q99", "pool_rel", "pool_q", "jaccard"])
        for rel99, pairs in pending_by_99item.items():
            for pp in pairs:
                # rel99/q99 来自语料与台账，属低信任文本：写表前统一公式中和
                w.writerow([csvsafe.neutralize(v) for v in
                            (rel99, pp["q99"], pp["pool_rel"], pp["pool_rel_q"], pp["jac"])])

    sample_path = config.BUILD_DIR / f"cluster_sample50{suffix}.md"
    lines = ["# cluster 强簇抽样（人工核准确率用）", "",
             f"- 阈值 auto={args.auto} / manual={args.manual}；抽样 {len(sample)}/{len(clusters_out)} 簇",
             "- 核法：看同簇成员的题是否真是同一题；误并请记簇内两行题文", ""]
    for k, c in enumerate(sample, 1):
        lines.append(f"## 簇 {k}（{c['size']} 成员，99 区 {c['n99']}）")
        for m in c["members"][:8]:
            tag = "【99】" if m["from99"] else "【库】"
            lines.append(f"- {tag} `{Path(m['rel']).name}`：{m['q']}")
        if len(c["members"]) > 8:
            lines.append(f"- …共 {c['size']} 成员")
        lines.append("")
    sample_path.write_text("\n".join(lines), encoding="utf-8")

    print(json.dumps({
        "docs": stats["docs"], "questions": stats["questions"],
        "clusters_ge2_with_pool": len(clusters_out),
        "answer_coverage": answer_coverage,
        "direct_strong_pairs": sum(len(r["strong"]) for r in direct.values()),
        "strong_pairs": len(strong), "pending_pairs": len(pending),
        "answer_conflicts": len(answer_conflicts),
        "verdict99": dict(cnt),
        "complete": result["complete"], "limit": result["limit"],
        "elapsed_s": round(time.perf_counter() - t0, 1),
    }, ensure_ascii=False, indent=1))
    print(f"[out] {out}\n[out] {pend_path}\n[out] {sample_path}")
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
