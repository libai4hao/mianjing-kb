# -*- coding: utf-8 -*-
"""切题评测 holdout 候选抽选与窗口标注工作纸（kb chunk-holdout）。

目的：为 `docs/40` 的 gold 评分模式准备一份**待人工确认**的 holdout 候选：
- 只读遍历 `source_documents.status='processed'` 且有 `document_products` 的文档；
- 排除 `eval/chunk_gold/dev_seed.json` 已冻结的 dev 文档，按 `chunk_seed.guess_doc_shape`
  的形态候选分层抽样（默认：编号题库 6 / 标题问答 5 / 笔试卷 5 / 面经清单 5 / 教程叙述 4，共 25 篇）；
- 为每篇分配固定标注窗口：短文档整篇；长文档按
  `sha256(doc_hash:text_sha256:holdout-v1)` 确定性抽取固定行数窗口（默认 120 行），
  **不读取切题器预测结果**，保证窗口不随切题算法改动而漂移；空文本窗口端点写 null
  （零题负样本，工作纸不产出行，汇总计入 `docs_empty`）；
- 输出两份文件：
  1) `--out`：仓库可跟踪的哈希/特征/窗口清单（不含原文或路径，`split=holdout`，
     `candidate_status=needs_confirmation`；`doc_shape_guess` **不是** gold 标签）；
  2) `--worksheet`：本机人工标注工作纸（在 `build/` 下，含 text_of 行文本，gitignored），
     不含当前切题器预测，避免标注被预测带偏。

本模块不写库、不改切题器；人工确认形态并完成窗口内穷尽标注后，按 `docs/40` gold 字段
写 `--score --set <gold.json>`。
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import random
import sqlite3
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import chunk_gold, chunk_regress, chunk_seed, chunker, extract  # noqa: E402
from mianjing_kb.kb import config, db as kbdb  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DEV_SEED_FILE = REPO_ROOT / "eval" / "chunk_gold" / "dev_seed.json"
OUT_FILE = REPO_ROOT / "eval" / "chunk_gold" / "holdout_seed.json"
MANIFEST_FILE = REPO_ROOT / "eval" / "datasets" / "manifest.json"
WORKSHEET_FILE = REPO_ROOT / "build" / "chunk_holdout_worksheet.json"
DEFAULT_QUOTAS = {
    "编号题库": 6,
    "标题问答": 5,
    "笔试卷": 5,
    "面经清单": 5,
    "教程叙述": 4,
}
DEFAULT_WINDOW_LINES = 120
DEFAULT_SAMPLE_SEED = 20261217
WINDOW_RULE_VERSION = "holdout-v1"


def load_dev_hashes(path: Path = DEV_SEED_FILE) -> set[str]:
    """读取 dev_seed.json 的 docs 键；文件缺失/结构非法必须报错（防静默把 dev 抽进 holdout）。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"dev_seed 不存在：{p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    docs = data.get("docs") if isinstance(data, dict) else None
    if not isinstance(docs, dict):
        raise ValueError("dev_seed 缺少 docs 对象")
    return {str(k) for k in docs.keys()}


def _frozen_dataset_paths(manifest_path: Path | None = None) -> set[Path]:
    """从数据集 manifest 收集 immutable=true 的冻结文件绝对路径。"""
    p = Path(manifest_path) if manifest_path is not None else MANIFEST_FILE
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    datasets = data.get("datasets") if isinstance(data, dict) else None
    if not isinstance(datasets, dict):
        return set()
    frozen: set[Path] = set()
    for entry in datasets.values():
        if not isinstance(entry, dict) or not entry.get("immutable"):
            continue
        rel = entry.get("path")
        if not rel:
            continue
        fp = Path(rel)
        if not fp.is_absolute():
            fp = REPO_ROOT / fp
        frozen.add(fp.resolve())
    return frozen


def guard_out_path(dst: Path, *, force: bool = False,
                   manifest_path: Path | None = None) -> None:
    """拒绝覆盖已存在的冻结清单（默认 holdout v1）；需显式 --force 或换新文件名。"""
    if force:
        return
    target = Path(dst).resolve()
    if not target.exists():
        return
    frozen = _frozen_dataset_paths(manifest_path)
    if target == OUT_FILE.resolve() or target in frozen:
        raise FileExistsError(
            f"拒绝覆盖冻结数据集文件：{target}；如需产出新版本请换 --out 文件名，"
            "确认要覆盖时显式加 --force")


def candidate_doc_rows(conn: sqlite3.Connection, exclude: set[str]) -> list[dict]:
    """processed 且有产物、且不在 dev 的文档（只取元数据，不读正文）。"""
    rows = []
    for r in conn.execute(
            "SELECT s.doc_hash, s.category, p.md_rel "
            "FROM source_documents s JOIN document_products p ON p.doc_hash=s.doc_hash "
            "WHERE s.status='processed' ORDER BY s.doc_hash"):
        dh = str(r["doc_hash"] or "")
        if not dh or dh in exclude:
            continue
        rows.append({"doc_hash": dh, "category": r["category"] or "",
                     "md_rel": r["md_rel"] or ""})
    return rows


def _window_for(lines: list[str], doc_hash: str, text_sha256: str,
                window_lines: int) -> tuple[int | None, int | None, str]:
    """确定性窗口：只用原文档身份/内容哈希，不依赖任何切题预测结果。

    空文本用 null 端点；短文档整篇；长文档按
    `sha256(doc_hash:text_sha256:WINDOW_RULE_VERSION)` 在合法起点内固定取一段，
    同一版本下文档内容不变则窗口永远不变，切题器算法怎么改都不影响标注样本。
    """
    n = len(lines)
    if n == 0:
        return None, None, "empty_text"
    if n <= window_lines:
        return 1, n, "full_doc"
    seed_src = f"{doc_hash}:{text_sha256}:{WINDOW_RULE_VERSION}".encode("utf-8")
    digest = hashlib.sha256(seed_src).hexdigest()
    rng = random.Random(int(digest[:16], 16))
    start = rng.randint(1, n - window_lines + 1)
    return start, start + window_lines - 1, "hash_seeded"


def profile_candidates(conn: sqlite3.Connection, corpus_root: Path,
                       rows: list[dict], *, window_lines: int = DEFAULT_WINDOW_LINES
                       ) -> tuple[list[dict], dict[str, str]]:
    """逐篇只读画像；返回 (records, texts)，texts 仅在内存中供工作纸生成。"""
    records = []
    texts: dict[str, str] = {}
    for row in rows:
        dh = row["doc_hash"]
        resolved = chunk_regress.resolve_text(conn, corpus_root, dh)
        if resolved is None:
            continue
        _raw, md_hash, path = resolved
        try:
            prod_text = extract.text_of(path)
        except Exception:
            continue
        if prod_text is None:
            continue
        lines = prod_text.splitlines()
        text_sha = chunk_gold._digest_text(prod_text)
        # n_pred 仅作为诊断特征落清单；候选分层与窗口都不读取预测结果。
        items = chunker.chunk_v2(prod_text).get("items") or []
        feat = chunk_seed.text_features(prod_text, len(items))
        shape, conf = chunk_seed.guess_doc_shape(feat, "", row["category"])
        ws, we, rule = _window_for(lines, dh, text_sha, window_lines)
        rec = {
            "doc_hash": dh,
            "category": row["category"],
            "split": "holdout",
            "status": "ok",
            "candidate_status": "needs_confirmation",
            "doc_shape_guess": shape,
            "doc_shape_confidence": conf,
            "md_sha256": md_hash,
            "text_sha256": text_sha,
            "features": feat,
            "n_lines": len(lines),
            "window_start_line": ws,
            "window_end_line": we,
            "window_rule": rule,
        }
        if not lines:
            # 空文本只作零题负样本：显式 null 窗口，不写 [1,1] 占位端点。
            rec["empty_text"] = True
        records.append(rec)
        texts[dh] = prod_text
    return records, texts


def select_holdout(records: list[dict], quotas: dict[str, int],
                   seed: int = DEFAULT_SAMPLE_SEED) -> list[dict]:
    """按形态候选分层抽样；同形态内固定随机种子，结果可复现。"""
    groups: dict[str, list[dict]] = collections.defaultdict(list)
    for rec in records:
        groups[rec["doc_shape_guess"]].append(rec)
    rng = random.Random(seed)
    picked: list[dict] = []
    for shape in sorted(quotas):
        pool = sorted(groups.get(shape, []), key=lambda r: r["doc_hash"])
        n = min(int(quotas[shape]), len(pool))
        chosen = sorted(rng.sample(pool, n), key=lambda r: r["doc_hash"])
        picked.extend(chosen)
    picked.sort(key=lambda r: (r["doc_shape_guess"], r["doc_hash"]))
    return picked


def make_manifest(records: list[dict], *, quotas: dict[str, int], seed: int,
                  window_lines: int, dev_seed: Path) -> dict:
    shapes = collections.Counter(r["doc_shape_guess"] for r in records)
    confs = collections.Counter(r["doc_shape_confidence"] for r in records)
    return {
        "schema": 1,
        "kind": "chunk_holdout_candidates",
        "created_at": date.today().isoformat(),
        "split": "holdout",
        "selection": {
            "method": "stratified_by_doc_shape_guess",
            "seed": seed,
            "quotas": {k: quotas[k] for k in sorted(quotas)},
            "window_lines": window_lines,
            "window_version": WINDOW_RULE_VERSION,
            "window_rule": "short:full_doc; long:hash_seeded; empty:null",
            "window_seed": "sha256(doc_hash:text_sha256:holdout-v1)",
            "prediction_dependency": "diagnostics_only",
            "excluded_dev_seed": str(dev_seed.name),
        },
        "summary": {
            "docs_total": len(records),
            "docs_ok": sum(1 for r in records if r.get("status") == "ok"),
            "docs_empty": sum(1 for r in records if r.get("empty_text")),
            "by_shape_guess": dict(sorted(shapes.items())),
            "by_confidence": dict(sorted(confs.items())),
            "note": "holdout 候选；doc_shape_guess 需人工确认后才可写 gold 标注的 doc_shape；"
                    "空文本为空窗口零题负样本（window=null、empty_text=true、无标注行）；"
                    "workpaper 含原文只在 build/，不入库",
        },
        "docs": {r["doc_hash"]: r for r in records},
    }


def make_worksheet(records: list[dict], texts: dict[str, str]) -> dict:
    docs = {}
    for r in records:
        dh = r["doc_hash"]
        lines = texts[dh].splitlines()
        ws, we = r["window_start_line"], r["window_end_line"]
        doc = {
            "doc_shape_guess": r["doc_shape_guess"],
            "doc_shape_confidence": r["doc_shape_confidence"],
            "split": "holdout",
            "window_start_line": ws,
            "window_end_line": we,
            "text_sha256": r["text_sha256"],
            "lines": ([] if ws is None else
                      [{"line_no": i, "text": lines[i - 1]}
                       for i in range(ws, min(we, len(lines)) + 1)]),
        }
        if ws is None:
            doc["empty_text"] = True
            doc["note"] = "空文本：无标注行，仅作零题负样本"
        docs[dh] = doc
    return {
        "schema": 1,
        "kind": "chunk_holdout_worksheet",
        "created_at": date.today().isoformat(),
        "note": "人工标注工作纸（仅本机 build/，含语料文本勿提交）：窗口内逐行标"
                "q_line_start/q_anchor/a_end_line；不要参考当前切题器预测",
        "docs": docs,
    }


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(kbdb.ro_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_quotas(raw: str | None) -> dict[str, int]:
    if not raw:
        return dict(DEFAULT_QUOTAS)
    out: dict[str, int] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError("--quotas 格式应为 形态:数量,形态:数量")
        shape, n = part.split(":", 1)
        shape = shape.strip()
        if shape not in DEFAULT_QUOTAS:
            raise ValueError(f"未知形态：{shape}")
        try:
            qty = int(n)
        except ValueError:
            raise ValueError(f"配额不是整数：{shape}:{n}") from None
        if qty < 1:
            raise ValueError(f"配额必须 >=1：{shape}:{qty}")
        out[shape] = qty
    if not out:
        raise ValueError("--quotas 为空")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="切题评测 holdout 候选抽选与窗口标注工作纸")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--dev-seed", default=str(DEV_SEED_FILE))
    ap.add_argument("--out", default=str(OUT_FILE))
    ap.add_argument("--force", action="store_true",
                    help="允许覆盖已存在的冻结清单（默认拒绝；新版本请换 --out 文件名）")
    ap.add_argument("--worksheet", default=str(WORKSHEET_FILE),
                    help="人工标注工作纸输出路径（默认 build/，含原文勿入库）")
    ap.add_argument("--window-lines", type=int, default=DEFAULT_WINDOW_LINES)
    ap.add_argument("--seed", type=int, default=DEFAULT_SAMPLE_SEED)
    ap.add_argument("--quotas", default=None,
                    help="覆盖比例，如 编号题库:6,笔试卷:5；默认 "
                         + ",".join(f"{k}:{v}" for k, v in DEFAULT_QUOTAS.items()))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        quotas = _parse_quotas(args.quotas)
    except ValueError as ex:
        ap.error(str(ex))
    if args.window_lines < 1:
        ap.error("--window-lines 必须 >= 1")
    try:
        guard_out_path(Path(args.out), force=args.force)
    except FileExistsError as ex:
        ap.error(str(ex))
    try:
        dev_hashes = load_dev_hashes(Path(args.dev_seed))
    except (OSError, ValueError) as ex:
        ap.error(f"读取 --dev-seed 失败：{ex}")
    conn = _ro_conn(Path(args.db))
    try:
        rows = candidate_doc_rows(conn, dev_hashes)
        records, texts = profile_candidates(conn, Path(args.corpus_root), rows,
                                            window_lines=args.window_lines)
    finally:
        conn.close()
    picked = select_holdout(records, quotas, seed=args.seed)
    manifest = make_manifest(picked, quotas=quotas, seed=args.seed,
                             window_lines=args.window_lines, dev_seed=Path(args.dev_seed))
    dst = Path(args.out)
    dst.parent.mkdir(parents=True, exist_ok=True)
    # newline="\n"：清单会被 eval/datasets/manifest.json 按工作区字节钉 sha256/size，
    # Windows 默认写 CRLF 会让同一份清单在 CI（LF 检出）里哈希/大小对不上。
    dst.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8",
                   newline="\n")
    ws = Path(args.worksheet)
    ws.parent.mkdir(parents=True, exist_ok=True)
    ws.write_text(json.dumps(make_worksheet(picked, texts), ensure_ascii=False, indent=1) + "\n",
                  encoding="utf-8", newline="\n")
    if args.json:
        print(json.dumps(manifest["summary"], ensure_ascii=False, indent=1))
    else:
        s = manifest["summary"]
        print(f"[ok] holdout 候选 {s['docs_total']} 篇 → {dst}")
        print(f"     shape_guess: {s['by_shape_guess']}")
        print(f"     标注工作纸（含原文，勿提交）→ {ws}")
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
