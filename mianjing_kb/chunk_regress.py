# -*- coding: utf-8 -*-
"""切题回归基线（docs/47 P0-3）：固定一批文档，改 `chunker` 前后跑同一组数。

问题：过去 7 天 18 次 `fix(chunker)`，每次只能"重跑全量看总数"，既贵又不可比；
一次盲重跑 `chunk_v2` 还把题数从 19,913 推到 36,515（docs/44 的反例）。

做法：锁 20 个 doc_hash（8 个目录噪声 / 6 个切块错位 / 6 个正常），只存 hash 与计数量，
不存原文，公开仓库可入库。改 chunker 后先跑：

    python -m mianjing_kb.chunk_regress --check          # 对比基线，超容差即 FAIL
    python -m mianjing_kb.chunk_regress --make           # 有意改变行为后重建基线

计量六项：题数、空答案、**弱题**（不满足 `_heading_questionish` 的题，即"章节标题/碎句被当题"）、
probe 数、`answer_head_dropped`、**a_bleed**（答案区里疑似吞了下一题题干，判据复用
`chunk_diag.bleed_lines`，避免诊断与门禁两套口径）。
容差（默认）：单篇题数 ±5%，总题数 ±2%，空答案总数 ±2%；
弱题 / probe / answer_head_dropped / a_bleed 一律**只许减不许增**（都是"边界没处理干净"的信号）。

`--meta` 侧车（`eval/chunk_regress/docs_meta.json`，可选）记录分层与重复对标注；
`features()` 把每篇的形态特征（代码围栏数、表格行数、最长答案、无题号题占比）落进基线，
用来回答"长答案 / 多代码块 / 无题号纯问答是否被回归集覆盖"。特征只记录、不参与判定。

**双口径**：生产抽题走 `extract.text_of() → chunk_v2()`，不是原始 md。2026-12-05 实测 20 篇
回归集上两者差异巨大（`541e8a8a2bcd0318` 1328 → 1100、`ffb5d631ecbee8b6` 1145 → 1288），
生产链路弱题 805 而原始 md 口径只有 465——只量原始 md 等于量错管线。故每篇同时记
`prod_*` 四项，并按 docs/16 G2-b 报 `structure_loss`（原始 md 能切出题、生产链路 0 题）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import chunker, extract  # noqa: E402
from mianjing_kb.chunk_diag import bleed_lines  # noqa: E402  同款串题判据，门禁与诊断不许两套口径
from mianjing_kb.kb import config, db as kbdb, paths, textio  # noqa: E402

DOC_TOL = 0.05          # 单篇题数相对容差
TOTAL_TOL = 0.02        # 总题数相对容差
EMPTY_TOL = 0.02        # 空答案总数相对容差
WEAK_ABS = 0            # 弱题只许减不许增
KEYS = ("questions", "empty_answers", "weak_questions", "probe", "answer_head_dropped",
        "a_bleed")
# 只许减不许增的指标：都是"边界没处理干净"的信号，涨了就是回归。
MONOTONIC_KEYS = ("weak_questions", "probe", "answer_head_dropped", "a_bleed")
PROD_PREFIX = "prod_"   # 生产链路（text_of → chunk_v2）口径前缀
PROD_KEYS = tuple(PROD_PREFIX + k for k in KEYS)
DEFAULT_META = "eval/chunk_regress/docs_meta.json"
# 仓库内自带回归素材（2026-12-10 评审 S1 剩余部分）：合成 md，不含真实语料，
# 不依赖台账/语料根，CI 里能真跑切题回归。
FIXTURE_DIR = "eval/chunk_regress/fixtures"
FIXTURE_BASELINE = "eval/chunk_regress/fixtures_baseline.json"


def measure(md_text: str) -> dict:
    """一篇文档的回归计量：题/空答案/弱题/probe/答案吞行/答案串题。"""
    v2 = chunker.chunk_v2(md_text)
    items = v2.get("items") or []
    weak = sum(1 for it in items if not chunker._heading_questionish(it["q"]))
    return {
        "questions": len(items),
        "empty_answers": sum(1 for it in items if not (it.get("a") or "").strip()),
        "weak_questions": weak,
        "probe": len(v2.get("probe") or []),
        # 题干后首行（判断词/纯数字）被水印或页码规则吞掉的数量：必须恒为 0
        "answer_head_dropped": int(v2.get("answer_head_dropped") or 0),
        # 答案区里"非空行前置"的问句/编号问句行：疑似下一题题干被吞进上一题答案
        "a_bleed": sum(1 for it in items if bleed_lines(it.get("a") or "")),
    }


def _first_line(md_text: str, span) -> str:
    """item span 里的第一个非空行（原文口径，题号前缀还在）。"""
    try:
        s, e = int(span[0]), int(span[1])
    except (TypeError, ValueError, IndexError):
        return ""
    for ln in md_text[s:e].splitlines():
        if ln.strip():
            return ln
    return ""


def _has_qnum(line: str) -> bool:
    """原文首行是否带题号（`_match_question` 的 qid 非 None）。"""
    m = chunker._match_question(line)
    return bool(m) and m[0] is not None


def features(md_text: str) -> dict:
    """文档形态特征（只记录、不参与判定）：用来核对回归集的覆盖面。

    - `code_fences`：围栏行数（``` / ~~~），多代码块样本的判据
    - `table_rows`：以 `|` 开头的行数，表格密集/跨页表格样本的判据
    - `max_answer_chars` / `long_answer_items`：长答案样本的判据
    - `no_qnum_ratio`：无题号题占比，无标号纯问答样本的判据。
      **必须按原文 span 首行判**：`chunk_v2` 出口的 `q` 已剥掉题号前缀，
      对清洗后的题干判"有没有题号"会恒为无题号（实测 25 篇候选全为 1.00）。
      行内粘连题号（`RE_GLUED`）不在 `_match_question` 覆盖内，按无题号计，属近似。
    """
    v2 = chunker.chunk_v2(md_text)
    items = v2.get("items") or []
    fences = sum(1 for ln in md_text.splitlines() if ln.strip().startswith(("```", "~~~")))
    tables = sum(1 for ln in md_text.splitlines() if ln.lstrip().startswith("|"))
    lens = [len(it.get("a") or "") for it in items]
    no_qnum = sum(1 for it in items
                  if not _has_qnum(_first_line(md_text, it.get("span") or ())))
    return {
        "code_fences": fences,
        "table_rows": tables,
        "max_answer_chars": max(lens) if lens else 0,
        "long_answer_items": sum(1 for n in lens if n >= 1000),
        "no_qnum_ratio": round(no_qnum / len(items), 4) if items else 0.0,
    }


def _shape_of(md_text: str) -> str:
    """形态候选（与 chunk_seed/035 同口径的启发式），只用于按形态分层出数。"""
    from mianjing_kb import chunk_seed
    feat = chunk_seed.text_features(md_text, 0)
    return chunk_seed.guess_doc_shape(feat, "", "")[0]


def _aggregate_by_shape(per: dict) -> dict:
    out: dict = {}
    for v in per.values():
        if v.get("missing"):
            continue
        shape = v.get("shape") or "未知"
        b = out.setdefault(shape, {"docs": 0, **{k: 0 for k in KEYS + PROD_KEYS}})
        b["docs"] += 1
        for k in KEYS + PROD_KEYS:
            b[k] += v.get(k, 0)
    return out


def load_meta(path: Path) -> dict:
    """读分层/重复对标注侧车；文件不存在或格式不对都视为"没标注"，不拦门禁。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    docs = data.get("docs")
    return docs if isinstance(docs, dict) else {}


def measure_chain(raw_text: str, prod_text: str) -> dict:
    """双口径计量：原始 md 与生产链路（`text_of` 产物）各量一遍。

    `structure_loss`：原始 md 能切出题、生产链路却 0 题——`text_of` 的 NFKC 归一或
    非结构性标题剥离把可切题的结构弄丢了（docs/16 G2-b），不许静默 0 题。

    生产链路文本为空**不算**丢结构：`text_of` 对低于 `config.TEXT_MIN_CHARS` 的件返回 `""`，
    生产也会把它判成 no_questions（同一门槛），此时「0 题」是口径一致而不是结构被剥掉。
    只有生产链路确实读到内容却切不出题，才说明归一/剥标题动了结构。
    """
    raw = measure(raw_text)
    prod = measure(prod_text) if prod_text else {k: 0 for k in KEYS}
    out = dict(raw)
    out.update({PROD_PREFIX + k: v for k, v in prod.items()})
    out["prod_empty"] = not (prod_text or "").strip()
    out["structure_loss"] = bool(raw["questions"] and not out["prod_empty"]
                                 and not prod["questions"])
    return out


def resolve_text(conn, corpus_root: Path, doc_hash: str) -> tuple[str, str, Path] | None:
    """doc_hash → (markdown 文本, 内容指纹, md 镜像路径)；md 镜像在 `20-题库MD/` 下。

    #6：返回内容指纹供基线绑定——PASS 必须对应基线时那份字节，
    同计数不同内容（换件/改写）不得冒充回归通过。
    """
    row = conn.execute(
        "SELECT md_rel FROM document_products WHERE doc_hash=? AND md_rel IS NOT NULL",
        (doc_hash,)).fetchone()
    if not row or not row[0]:
        return None
    rel = str(row[0])
    # md_rel 来自台账（低信任）：必须按语料根 containment 解析，绝对路径/`..`/链接越界一律跳过。
    for base in (corpus_root / "20-题库MD", corpus_root):
        try:
            path = paths.safe_join(base, rel, must_exist=True)
            paths.ensure_no_link(path, root=base)     # M19：读之前重查链接链
        except paths.UnsafePath:
            continue
        data = textio.read_bytes(path, root=base)     # #64：句柄级 no-follow 读
        # 2026-12-10 评审 M3：原始 md 口径必须与生产链路同一解码顺序（kb/textio：
        # utf-8-sig → gb18030 → utf-8 replace）。旧实现用 utf-8 + errors="ignore"，
        # 非 UTF-8（gb18030）件会被静默丢字节，双口径对比就把"解码差异"误判成
        # "切题差异"，structure_loss 判定随之不可靠。
        # 评审 T65：解码直接吃刚读到的 data（textio.decode_bytes），不再为取正文重读一次文件——
        # 指纹与被测文本因此同源；`extract.text_of()` 的那次读属台账记录的已知窗口。
        text, _enc = textio.decode_bytes(data)
        return text, _digest(data), path
    return None


def _digest(data: bytes) -> str:
    """内容指纹：sha256 十六进制按 4 位一组用 `_` 分隔。

    裸 64 位十六进制串里可能出现 11 位连续数字（实测本仓基线命中过一次），
    会被 privacy_scan 的 `cn_mobile` 判成手机号并拦住提交。`_` 不在规则的 `[ -]?` 里，
    单组最多 4 位数字，跨组匹配不了——指纹照样逐位可比，只是不再冒充 PII。
    """
    import hashlib
    h = hashlib.sha256(data).hexdigest()
    return "_".join(h[i:i + 4] for i in range(0, len(h), 4))


def run(doc_hashes: list[str], db_path: Path, corpus_root: Path,
        meta: dict | None = None) -> dict:
    import sqlite3
    conn = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    per = {}
    try:
        for h in doc_hashes:
            got = resolve_text(conn, corpus_root, h)
            if got is None:
                per[h] = {"missing": True}
                continue
            text, md_hash, path = got
            prod = extract.text_of(path)
            if prod is None:      # 读取/解析失败，与镜像缺失同待遇
                per[h] = {"missing": True}
                continue
            per[h] = {**measure_chain(text, prod), "md_hash": md_hash,
                      "shape": _shape_of(text), "features": features(text)}
            note = (meta or {}).get(h)
            if isinstance(note, dict):
                per[h]["meta"] = note
    finally:
        conn.close()
    ok = [v for v in per.values() if not v.get("missing")]
    total = {k: sum(v.get(k, 0) for v in ok) for k in KEYS + PROD_KEYS}
    return {"docs": len(doc_hashes),
            "missing": sum(1 for v in per.values() if v.get("missing")),
            "structure_loss": sum(1 for v in ok if v.get("structure_loss")),
            "total": total, "by_shape": _aggregate_by_shape(per), "per_doc": per}


def run_fixtures(md_dir: Path) -> dict:
    """仓库内 fixture 回归：`md_dir/*.md` 当"镜像"，文档名即 doc_hash（S1 剩余部分）。

    与 `run()` 的区别只有取文本的一步：这里不查 `document_products`、不碰语料根，
    直接读仓库内合成 md；生产链路文本仍走 `extract.text_of`（md/txt 分支），
    所以双口径（原始 md vs text_of）照旧成立，CI 不需要台账或真实语料。
    """
    per = {}
    for p in sorted(Path(md_dir).glob("*.md")):
        h = p.stem
        try:
            data = p.read_bytes()
        except OSError:
            per[h] = {"missing": True}
            continue
        text, _enc = textio.decode_bytes(data)
        prod = extract.text_of(p)
        per[h] = {**measure_chain(text, prod if prod is not None else ""),
                  "md_hash": _digest(data), "shape": _shape_of(text), "features": features(text)}
    ok = [v for v in per.values() if not v.get("missing")]
    total = {k: sum(v.get(k, 0) for v in ok) for k in KEYS + PROD_KEYS}
    return {"docs": len(per),
            "missing": sum(1 for v in per.values() if v.get("missing")),
            "structure_loss": sum(1 for v in ok if v.get("structure_loss")),
            "total": total, "by_shape": _aggregate_by_shape(per), "per_doc": per}


def compare(cur: dict, base: dict) -> dict:
    """按容差判 PASS/FAIL；返回可读的违规项。

    #5：基线自身必须完整——基线侧 missing 不再被静默跳过；
    清单里的文档在基线中缺失同样 FAIL（不完整基线没有比较资格）。
    #6：基线记录了 md_hash 时逐篇比对内容指纹，变了即 FAIL（须显式 --make 重建）。
    structure_loss：生产链路丢题，与基线无关，无条件 FAIL。
    """
    fails = []
    if base.get("missing"):
        fails.append(f"基线不完整：{base['missing']} 篇 missing（须重建完整基线）")
    b_total = base.get("total") or {}
    c_total = cur.get("total") or {}
    for key, tol in (("questions", TOTAL_TOL), ("empty_answers", EMPTY_TOL),
                     ("prod_questions", TOTAL_TOL), ("prod_empty_answers", EMPTY_TOL)):
        b, c = b_total.get(key, 0), c_total.get(key, 0)
        limit = max(1, int(round(b * tol)))
        if abs(c - b) > limit:
            fails.append(f"{key}: {b} → {c}（容差 ±{limit}）")
    for key in ("weak_questions", "prod_weak_questions"):
        b, c = b_total.get(key, 0), c_total.get(key, 0)
        if c - b > WEAK_ABS:
            fails.append(f"{key}: {b} → {c}（弱题只许减不许增）")
    # 题干后首行被吞 = 答案静默丢失，与弱题同口径：只许减不许增
    for key in ("answer_head_dropped", "prod_answer_head_dropped"):
        b, c = b_total.get(key, 0), c_total.get(key, 0)
        if c - b > 0:
            fails.append(f"{key}: {b} → {c}（题干后首行被水印/页码吞掉）")
    # probe（未归属区块）与 a_bleed（答案串题）同口径：只许减不许增
    for key in ("probe", "prod_probe", "a_bleed", "prod_a_bleed"):
        b, c = b_total.get(key, 0), c_total.get(key, 0)
        if c - b > 0:
            why = "未归属区块（probe）" if key.endswith("probe") else "答案串题（bleed）"
            fails.append(f"{key}: {b} → {c}（{why}只许减不许增）")
    cur_per = cur.get("per_doc") or {}
    for h, cur_doc in cur_per.items():
        if cur_doc.get("structure_loss"):
            fails.append(f"{h}: structure_loss（原始 md 有题、生产链路 0 题）")
        if h not in (base.get("per_doc") or {}):
            fails.append(f"{h}: 基线缺少该文档（基线与清单不一致，须重建）")
    for h, base_doc in (base.get("per_doc") or {}).items():
        if base_doc.get("missing"):
            continue
        cur_doc = cur_per.get(h) or {}
        if cur_doc.get("missing"):
            fails.append(f"{h}: 镜像缺失（基线有、现在读不到）")
            continue
        if base_doc.get("md_hash") and cur_doc.get("md_hash") \
                and base_doc["md_hash"] != cur_doc["md_hash"]:
            fails.append(f"{h}: 镜像内容已变化（md_hash 不符，须 --make 重建基线）")
            continue
        for key in ("questions", "prod_questions"):
            b, c = base_doc.get(key, 0), cur_doc.get(key, 0)
            limit = max(1, int(round(b * DOC_TOL)))
            if abs(c - b) > limit:
                fails.append(f"{h}: {key} {b} → {c}（单篇容差 ±{limit}）")
    return {"verdict": "FAIL" if fails else "PASS", "fails": fails}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="切题回归基线：固定 doc_hash 清单，改 chunker 前后比数")
    ap.add_argument("--docs", default="eval/chunk_regress/docs.txt", help="每行一个 doc_hash")
    ap.add_argument("--baseline", default="eval/chunk_regress/baseline.json")
    ap.add_argument("--meta", default=DEFAULT_META,
                    help="分层/重复对标注侧车（可选，缺失不拦门禁）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--make", action="store_true", help="重建基线（有意改变行为后才用，需配 --force）")
    ap.add_argument("--force", action="store_true",
                    help="配合 --make：确认覆盖现有基线（防顺手重建把门禁变绿）")
    ap.add_argument("--check", action="store_true", help="对比基线（默认行为）")
    ap.add_argument("--fixtures", nargs="?", const=FIXTURE_DIR, default=None,
                    help="用仓库内合成 md 当回归集（默认 eval/chunk_regress/fixtures），"
                         "不需要台账/语料根，CI 可跑；配套基线默认 fixtures_baseline.json")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    fixture_dir = Path(args.fixtures) if args.fixtures else None
    if fixture_dir is not None:
        if not fixture_dir.is_dir():
            print(f"[fatal] fixture 目录不存在：{fixture_dir}", file=sys.stderr)
            return 2
        result = run_fixtures(fixture_dir)
        baseline_arg = args.baseline
        if baseline_arg == "eval/chunk_regress/baseline.json":
            baseline_arg = FIXTURE_BASELINE   # fixtures 模式默认写/读独立基线
        return _finish(result, Path(baseline_arg), args)

    docs_path = Path(args.docs)
    hashes = [x.strip() for x in docs_path.read_text(encoding="utf-8").splitlines()
              if x.strip() and not x.startswith("#")]
    if not hashes:
        print(f"[fatal] 清单为空：{docs_path}", file=sys.stderr)
        return 2
    result = run(hashes, Path(args.db), Path(args.corpus_root),
                 meta=load_meta(Path(args.meta)))
    return _finish(result, Path(args.baseline), args)


def _finish(result: dict, baseline_path: Path, args) -> int:
    """--make / --check 的共用出口（语料模式与 fixtures 模式同一套判定）。"""
    if args.make:
        # #5：不完整测量不得成为基线——全缺失/部分缺失的基线会让 --check 空过。
        if result["missing"]:
            print(f"[fatal] {result['missing']}/{result['docs']} 篇镜像读不到，"
                  "拒绝生成不完整基线；先修复语料/台账再 --make", file=sys.stderr)
            return 2
        # structure_loss 不得基线化：生产链路丢题必须先修 text_of / chunker。
        if result["structure_loss"]:
            lost = [h for h, v in result["per_doc"].items() if v.get("structure_loss")]
            print(f"[fatal] {result['structure_loss']} 篇 structure_loss"
                  f"（原始 md 有题、生产链路 0 题）：{', '.join(lost)}；"
                  "拒绝生成基线，先修 text_of/chunker", file=sys.stderr)
            return 2
        # 2026-12-10 评审 S1：基线是切题回归门禁的唯一事实，--make 能自证重建，
        # "改完 chunker 顺手 --make" 就把门禁变绿。写基线必须显式 --force。
        if not args.force:
            print("[fatal] --make 会覆盖现有基线：确认切题行为是有意改变后加 --force；"
                  "只想对比请用 --check（不写基线）。", file=sys.stderr)
            return 2
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n",
                                 encoding="utf-8")
        print(json.dumps({"baseline": str(baseline_path), "total": result["total"],
                          "missing": result["missing"],
                          "structure_loss": result["structure_loss"]}, ensure_ascii=False))
        return 0

    if not baseline_path.exists():
        print(f"[fatal] 基线不存在：{baseline_path}（先跑 --make）", file=sys.stderr)
        return 2
    base = json.loads(baseline_path.read_text(encoding="utf-8"))
    verdict = compare(result, base)
    if args.json:
        print(json.dumps({"current": result["total"], "baseline": base.get("total"),
                          "structure_loss": result["structure_loss"],
                          "by_shape": result.get("by_shape"),
                          "baseline_by_shape": base.get("by_shape"),
                          **verdict}, ensure_ascii=False, indent=1))
    else:
        print(f"[{verdict['verdict'].lower()}] 题 {result['total']['questions']} "
              f"(基线 {base.get('total', {}).get('questions')})，"
              f"空答案 {result['total']['empty_answers']}，"
              f"弱题 {result['total']['weak_questions']}，缺 {result['missing']} 篇")
        print(f"       原始 md：probe {result['total']['probe']}，"
              f"答案吞行 {result['total']['answer_head_dropped']}，"
              f"答案串题 {result['total']['a_bleed']}")
        print(f"       生产链路：题 {result['total']['prod_questions']}，"
              f"空答案 {result['total']['prod_empty_answers']}，"
              f"弱题 {result['total']['prod_weak_questions']}，"
              f"probe {result['total']['prod_probe']}，"
              f"答案吞行 {result['total']['prod_answer_head_dropped']}，"
              f"答案串题 {result['total']['prod_a_bleed']}，"
              f"structure_loss {result['structure_loss']} 篇")
        for shape, b in sorted((result.get("by_shape") or {}).items()):
            print(f"       形态[{shape}]：{b['docs']} 篇，题 {b['questions']}，"
                  f"空答案 {b['empty_answers']}，弱题 {b['weak_questions']}，"
                  f"prod 题 {b['prod_questions']}，a_bleed {b['a_bleed']}")
        for f in verdict["fails"]:
            print("  - " + f)
    return 0 if verdict["verdict"] == "PASS" else 1


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
