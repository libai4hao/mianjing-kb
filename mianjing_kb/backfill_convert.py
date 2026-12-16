# -*- coding: utf-8 -*-
"""backfill_convert：G1/G2 缺口补录驱动（356 篇"classified 但无 md"）。

链路：台账圈定缺口 → 复用语料侧 convert_one.py 转 md → 低CJK/崩溃的进 OCR 清单
     → 复用 ocr_pages.py --batch 跑 OCR → 把 OCR 全文落成 md（补跑转换的下半段）。

判定"缺口"的口径（与 docs/15 G1/G2 一致）：
  1) source_documents.status='classified' 且源文件仍在
  2) 20-题库MD 里找不到同名 md（按 stem 归一化：去前导序号）
  3) 该源 doc_hash 与匹配到的 md-mirror hash 在 questions 里都没有题

用法：
    python -m mianjing_kb.backfill_convert --plan                 # 圈缺口，写 build/backfill_a.json
    python -m mianjing_kb.backfill_convert --convert --limit 5    # 先转 5 篇验证
    python -m mianjing_kb.backfill_convert --convert              # 全量（断点续跑）
    python -m mianjing_kb.backfill_convert --convert --only-pdf   # 只转 PDF
    python -m mianjing_kb.backfill_convert --ocr-list             # 导出 OCR 清单
    python -m mianjing_kb.backfill_convert --merge-ocr            # 把已有 OCR 全文落成 md
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb.kb import (  # noqa: E402
    config, db as kbdb, hashing, mdmap, paths, status, textmetrics, wlock)

BUILD = Path(config.BUILD_DIR)
LEDGER = Path(config.DB_PATH)
SEARCH_DB = BUILD / "面经库.db"
MD_ROOT = Path(config.QUESTION_MD_DIR)
CORPUS = Path(config.CORPUS_ROOT)
# #13：转化器仓内优先（vendored 固定版）；语料侧仅作 fallback，
# 不再默认执行语料树里的 Python 脚本。
_REPO_CONVERTER = REPO / "mianjing_kb" / "kb" / "convert_one.py"
_CORPUS_CONVERTER = CORPUS / "21-面经数据库" / "tools" / "convert_one.py"
CONVERTER = _REPO_CONVERTER if _REPO_CONVERTER.is_file() else _CORPUS_CONVERTER

PLAN_FILE = BUILD / "backfill_a.json"
CONVERT_LOG = BUILD / "backfill_convert_log.json"
OCR_LIST_FILE = BUILD / "ocr_needed_backfill.json"
# 旧 MD 备份必须放在派生目录之外；写进 20-题库MD 会被 mdmap 当孤儿 MD 再抽取
MD_BACKUP_DIRNAME = "backfill_md_backup"

CAT_MAP = {"题库": "题库", "真题": "真题", "面经": "面经", "个人面经": "个人面经", "专题笔记": "专题笔记"}
NOW = lambda: datetime.now().strftime("%Y-%m-%dT%H:%M:%S")  # noqa: E731


def _stem(name: str) -> str:
    """stem 归一：剥同名冲突 hash 后缀（__hash8 / _hash8）+ 去首尾空白 + 小写 +
    去前导序号——台账文件名可能带尾随空格，md 侧 safe_name 已 strip。
    不剥 hash 后缀会让 backfill 自产的 __hash8 md 全部匹配脱靶（2026-11-17 审核修复）。"""
    s = Path(name).stem.strip().lower()
    s = re.sub(r"_{1,2}[0-9a-f]{8}$", "", s)
    return re.sub(r"^\d+[-_.\s]*", "", s)


def _search_hashes() -> set[str]:
    """有题的 doc_hash 集合（源 hash + md-mirror hash，与 extract 口径一致）。

    审核修复（2026-11-17）：原读面经库.db（派生库，陈旧则漏判），改读台账 kb.sqlite
    的 questions——它是全量事实源且随 extract 即时更新。
    """
    import sqlite3 as s3
    con = s3.connect(kbdb.ro_uri(LEDGER), uri=True)
    try:
        return {r[0] for r in con.execute("SELECT DISTINCT doc_hash FROM questions")}
    finally:
        con.close()


def build_plan() -> list[dict]:
    """圈定转换缺口。口径对齐 docs/15 G1（2026-11-17 审核后放宽）：

    classified 且源在盘的每篇，只要【没有任何 md 覆盖】就进 plan——
    原口径"源或镜像有题就跳过"会把「有题但没 md」的 477 篇漏在 G1 外；
    现在只有「md 已存在且（源或镜像）有题」才算已覆盖。
    """
    md_by_stem: dict[str, list[str]] = {}
    if MD_ROOT.exists():
        for p in MD_ROOT.rglob("*.md"):
            if mdmap.PRE_BACKUP_RE.search(p.stem):
                continue
            rel = p.relative_to(MD_ROOT).as_posix()
            md_by_stem.setdefault(_stem(p.name), []).append(rel)
    qs = _search_hashes()
    import hashlib
    led = sqlite3.connect(kbdb.ro_uri(LEDGER), uri=True)
    led.row_factory = sqlite3.Row
    rows = led.execute(
        "SELECT doc_hash, file_name, ext, category, topic, src_path "
        f"FROM source_documents WHERE status='{status.CLASSIFIED}'").fetchall()
    led.close()

    plan, skip = [], []
    for r in rows:
        src = Path(r["src_path"])
        if not src.exists():
            skip.append({"doc_hash": r["doc_hash"], "file_name": r["file_name"], "why": "src_missing"})
            continue
        cands = md_by_stem.get(_stem(r["file_name"]), [])
        covered = False          # 有 md 且（源或镜像）有题 = G1 已覆盖
        has_md = bool(cands)
        for rel in cands:
            h = hashlib.sha256(("md-mirror:" + rel).encode()).hexdigest()[:16]
            if h in qs or r["doc_hash"] in qs:
                covered = True
                skip.append({"doc_hash": r["doc_hash"], "file_name": r["file_name"],
                             "why": "md_mirror_has_questions", "md": rel})
                break
        if covered:
            continue
        if has_md:
            # md 存在但切不出题（G2 ③，多为讲解型 md，chunker v2 已知局限）——转 md 无意义
            skip.append({"doc_hash": r["doc_hash"], "file_name": r["file_name"],
                         "why": "md_exists_zero_questions", "md": cands[0]})
            continue
        try:
            rel_src = src.relative_to(CORPUS).as_posix()
        except ValueError:
            skip.append({"doc_hash": r["doc_hash"], "file_name": r["file_name"], "why": "outside_corpus"})
            continue
        cat = CAT_MAP.get(r["category"] or "") or ("面经" if "面经" in (r["category"] or "") else "题库")
        plan.append({
            "doc_hash": r["doc_hash"], "rel": rel_src, "title": r["file_name"],
            "ext": (r["ext"] or src.suffix), "category": cat,
            "topic": r["topic"] or "综合", "src_path": str(src),
            "size": src.stat().st_size,
        })
    plan.sort(key=lambda x: (-x["size"]))
    PLAN_FILE.write_text(json.dumps({"generated_at": NOW(), "plan": plan, "skip": skip},
                                    ensure_ascii=False, indent=1), encoding="utf-8")
    by_ext: dict[str, int] = {}
    for p in plan:
        by_ext[p["ext"]] = by_ext.get(p["ext"], 0) + 1
    print(json.dumps({"缺口件数": len(plan), "按扩展名": by_ext, "跳过": len(skip)}, ensure_ascii=False))
    for s in skip[:5]:
        print("  skip:", s)
    return plan


def _run_one(entry: dict, extractor: str = "pymupdf4llm") -> dict | None:
    tmpd = Path(tempfile.mkdtemp(prefix="bf_"))
    ej, rj = tmpd / "e.json", tmpd / "r.json"
    ej.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
    try:
        p = subprocess.run([sys.executable, "-I", str(CONVERTER), str(ej), str(rj),
                            "--extractor", extractor],
                           capture_output=True, timeout=300, cwd=str(tempfile.gettempdir()))
        if rj.exists():
            return json.loads(rj.read_text(encoding="utf-8"))
        return {"rel": entry["rel"], "ok": False,
                "err": f"no_result rc={p.returncode} {(p.stderr or b'')[-200:]!r}"}
    except subprocess.TimeoutExpired:
        return {"rel": entry["rel"], "ok": False, "err": "timeout300"}
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


def _target_md(entry: dict) -> Path:
    """受限目标：<mdroot>/<允许的 category>/<单段 topic>/<安全 stem>.md。"""
    category = CAT_MAP.get(entry.get("category") or "")
    if category is None:
        raise paths.UnsafePath(f"非法 category: {entry.get('category')!r}")

    def segment(value: str) -> str:
        result = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", str(value)).strip(" .")[:80]
        if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", result, re.I):
            result = "_" + result
        return result

    title = PurePosixPath(str(entry.get("title") or "").replace("\\", "/")).name
    stem = segment(PurePosixPath(title).stem)
    topic = segment(entry.get("topic") or "综合") or "综合"
    if not stem:
        raise paths.UnsafePath("title 为空或不是有效文件名")
    return paths.safe_join(MD_ROOT, Path(category) / topic / f"{stem}.md")


def _hash_suffix(entry: dict) -> str:
    """md 文件名后缀：doc_hash 前 8 位（同名件互不覆盖；extract 按路径算 hash 仍然稳定）。"""
    h = entry.get("doc_hash") or ""
    return h[:8] or "nohash"


def _rename_to_hashed(entry: dict) -> Path | None:
    """把 convert_one 刚写出的 <stem>.md 改名成 <stem>__<hash8>.md，避免同名覆盖。"""
    t = _target_md(entry)
    if not t.exists():
        return None
    new = t.with_name(f"{t.stem}__{_hash_suffix(entry)}{t.suffix}")
    try:
        if new.exists():
            new.unlink()
        t.rename(new)
        return new
    except OSError:
        return t


def _backup_old_md(tgt: Path) -> Path | None:
    """把将被重转覆盖的旧 MD 收进 build/backfill_md_backup，保留相对层级。

    绝不能落在 MD_ROOT 里：`__pre` 文件会被 mdmap 当孤儿 MD 再次抽取，污染题池。
    已有同名备份时顺延 `__pre1`…（R6-23：不覆盖/删除历史唯一原件备份）。
    """
    try:
        rel = tgt.relative_to(MD_ROOT)
    except ValueError:
        return None
    root = Path(BUILD) / MD_BACKUP_DIRNAME
    dst = root / rel
    n = 0
    while True:
        bak = dst.with_name(f"{dst.stem}__pre{n}{dst.suffix}" if n
                            else f"{dst.stem}__pre{dst.suffix}")
        if not bak.exists():
            break
        n += 1
    try:
        bak.parent.mkdir(parents=True, exist_ok=True)
        try:
            tgt.rename(bak)
        except OSError:
            # BUILD 与 MD_ROOT 跨盘时 rename 会失败；shutil.move 先复制再删源。
            shutil.move(str(tgt), str(bak))
        return bak
    except OSError as ex:
        print(f"[warn] 旧 MD 备份失败（保留原文件，不覆盖）：{tgt} -> {bak}: {ex}",
              file=sys.stderr)
        return None


def rehash_existing() -> None:
    """给已转好但还没带 hash 后缀的 md 补改名（断点续跑前的一次性修正）。"""
    log = json.loads(CONVERT_LOG.read_text(encoding="utf-8")) if CONVERT_LOG.exists() else []
    plan = {p["rel"]: p for p in json.loads(PLAN_FILE.read_text(encoding="utf-8"))["plan"]}
    moved = 0
    for rec in log:
        if not rec.get("ok"):
            continue
        e = plan.get(rec["rel"])
        if not e:
            continue
        got = _rename_to_hashed(e)
        if got and got.name != _target_md(e).name:
            moved += 1
    print(json.dumps({"rehashed": moved}, ensure_ascii=False))


def convert(limit: int = 0, only_pdf: bool = False) -> None:
    if int(limit) < 0:
        raise ValueError("limit 必须大于等于 0（0 表示不限制）")
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))["plan"] if PLAN_FILE.exists() else build_plan()
    log = json.loads(CONVERT_LOG.read_text(encoding="utf-8")) if CONVERT_LOG.exists() else []
    done = {l["rel"] for l in log if l.get("ok")}
    todo = [e for e in plan if e["rel"] not in done]
    if only_pdf:
        todo = [e for e in todo if e["ext"].lower() == ".pdf"]
    if limit:
        todo = todo[:limit]
    ocr: list[dict] = []
    t0 = time.perf_counter()
    ok = fail = 0
    from mianjing_kb.kb.atomic import atomic_write_text   # R6-24：断点文件必须原子落盘
    for i, e in enumerate(todo):
        # 转换前：目标 md 若已存在（同名件先写过），先按 hash 后缀改名收走，杜绝覆盖
        tgt = _target_md(e)
        if tgt.exists():
            # R6-23（2026-11-30 审核）：旧实现 bak.unlink() 会把上次崩溃留下的
            # **唯一原件备份**删掉。已存在就顺延找不冲突落点，禁删旧备份。
            # 2026-12-16：备份移出 MD_ROOT，避免 __pre 被 mdmap 当孤儿 MD 再抽取。
            if _backup_old_md(tgt) is None:
                # 备份失败时不能继续转换：目标仍存在，写新 MD 会覆盖唯一旧产物。
                fail += 1
                rec = {"rel": e["rel"], "doc_hash": e["doc_hash"], "at": NOW(),
                       "md": None, "ok": False, "err": "旧 MD 备份失败，拒绝覆盖"}
                log = [l for l in log if l["rel"] != e["rel"]] + [rec]
                ocr.append({"rel": e["rel"], "file_name": e["title"], "why": rec["err"]})
                atomic_write_text(CONVERT_LOG, json.dumps(log, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
                print(f"[{i+1}/{len(todo)}] FAIL {e['rel']} {rec['err']}", flush=True)
                continue
        r = _run_one(e)
        if r is None or not r.get("ok") and r.get("extractor") == "pymupdf4llm":
            r2 = _run_one(e, "pypdf")
            r = r2 if (r2 and r2.get("ok")) else (r or r2 or {})
        md_hashed = _rename_to_hashed(e) if r and r.get("ok") else None
        rec = {"rel": e["rel"], "doc_hash": e["doc_hash"], "at": NOW(),
               "md": str(md_hashed.relative_to(MD_ROOT).as_posix()) if md_hashed else None,
               **(r or {})}
        log = [l for l in log if l["rel"] != e["rel"]] + [rec]
        if rec.get("ok"):
            ok += 1
        else:
            fail += 1
            ocr.append({"rel": e["rel"], "file_name": e["title"], "why": rec.get("err")})
        # R6-24：每件截断重写 CONVERT_LOG，半途崩溃留截断 JSON，下次 json.loads 直接
        # 让断点续跑瘫痪——atomic_write_text 先写临时件再原子改名。
        atomic_write_text(CONVERT_LOG, json.dumps(log, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        print(f"[{i+1}/{len(todo)}] {'OK' if rec.get('ok') else 'FAIL'} {e['rel']} "
              f"{(rec.get('chars') or '')} {rec.get('err') or ''}", flush=True)
        if (i + 1) % 20 == 0:
            atomic_write_text(OCR_LIST_FILE, json.dumps(ocr, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    atomic_write_text(OCR_LIST_FILE, json.dumps(ocr, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print(json.dumps({"ok": ok, "fail": fail, "ocr_needed": len(ocr),
                      "elapsed_sec": round(time.perf_counter() - t0, 1)}, ensure_ascii=False))


def write_ocr_list() -> None:
    log = json.loads(CONVERT_LOG.read_text(encoding="utf-8")) if CONVERT_LOG.exists() else []
    ocr = [{"rel": l["rel"], "file_name": Path(l["rel"]).name, "why": l.get("err")}
           for l in log if not l.get("ok")]
    OCR_LIST_FILE.write_text(json.dumps([o["rel"] for o in ocr], ensure_ascii=False, indent=1),
                             encoding="utf-8")
    print(json.dumps({"ocr_list": str(OCR_LIST_FILE), "count": len(ocr)}, ensure_ascii=False))


def merge_ocr(*, allow_unverified: bool = False) -> dict | None:
    """把 build/ocr_text/<rel>.txt 落成 20-题库MD/<category>/<topic>/<stem>.md（无 md 的件）。

    K13 修正（2026-11-17）：同名不同件（多份「投资分析.docx」分属百度/美团/迅雷）原按
    "同 stem 存在即跳过"会被误吞，改为 backfill 落盘同款 __<hash8> 后缀口径：
    hash 取 plan 条目 doc_hash[:8]，无 plan 时算源文件 sha256[:8]；以本 rel 自己的
    hash 后缀 md 是否已存在判幂等。

    返回 None 表示前置条件不成立（根不是绝对路径），调用方应退出 2。

    `allow_unverified`（评审 T81②）：缺 `.meta.json` 侧车的历史 OCR 文本默认 fail-closed
    跳过（无法证明"属于当前 PDF 且覆盖全页"）；显式开启时放行，但单独计 `unverified`——
    两种口径都留着，靠命令行显式选择，不靠猜。
    """
    # 评审 T81：根必须是绝对路径。未设环境变量时 config 留着相对占位，safe_join 会把它落到 cwd、
    # 而下面那条 `except UnsafePath: src_pdf=None` 又会把"根没配"降级成"源件缺失"——
    # 等于完整性校验在错配置下整体失效（docs/67 §2 R1）。
    for env_name, root in (("KB_CORPUS_ROOT", Path(CORPUS)), ("20-题库MD", Path(MD_ROOT))):
        if not root.is_absolute():
            print(json.dumps({"verdict": "ABORT", "why": f"{env_name} 根不是绝对路径：{root}",
                              "note": "merge_ocr 需要绝对语料根；先设 KB_CORPUS_ROOT 等环境变量"},
                             ensure_ascii=False, indent=1), file=sys.stderr)
            return None
    plan = {p["rel"]: p for p in json.loads(PLAN_FILE.read_text(encoding="utf-8"))["plan"]} \
        if PLAN_FILE.exists() else {}
    # 审核修复（2026-11-17）：源 rel 已有 md（backfill ok / gate_report 落盘行）→ 跳过，
    # 否则同一源会既落正式 md 又落 __hash 副本，镜像题重复计频
    rel_to_md: dict[str, Path] = {}
    log_p = BUILD / "backfill_convert_log.json"
    if log_p.exists():
        for l in json.loads(log_p.read_text(encoding="utf-8")):
            if l.get("ok") and l.get("md"):
                rel_to_md[l["rel"]] = MD_ROOT / l["md"]
    gate_p = BUILD / "gate_report.json"
    if gate_p.exists():
        for r in json.loads(gate_p.read_text(encoding="utf-8")).get("rows", []):
            m = r.get("md")
            if m and Path(m).exists():
                rel_to_md[r["rel"].replace("\\", "/")] = Path(m)   # gate 行 rel 是反斜杠，统一 posix
    ocr_root = BUILD / "ocr_text"
    made = 0
    # 评审 T81：跳过原因分桶。原实现把"已有 md / 空文本 / 完整性未过 / 同名冲突"共用一个
    # skipped，输出 {"new_md","skipped"} 无法解释"缺口在哪一类"——而这正是 T59 要解决的问题。
    skip = dict.fromkeys(("has_md", "empty", "lowcjk", "no_sidecar", "incomplete",
                          "ambiguous", "unverified"), 0)
    for txt in sorted(ocr_root.rglob("*.txt")):
        rel = txt.relative_to(ocr_root).as_posix()
        src_rel = rel[:-4] if rel.endswith(".txt") else rel   # 去掉 ".pdf.txt" 里的 .txt
        stem = Path(src_rel).stem
        # 已有 md 的件最先出局（评审 T81：原顺序要先读正文、再开 PDF + 两次 sha256 才判跳过）
        if src_rel in rel_to_md and Path(rel_to_md[src_rel]).exists():
            skip["has_md"] += 1
            continue
        # 评审 T59：落 md 前必须过非空/CJK/完整性校验（与 ocr_merge / convert_one 同口径）——
        # 空 OCR 文本被写成 md 后，下一轮 build_plan 判 has_md=True 永久跳过，缺口被静默固化成
        # "已覆盖"，G1/G2 再也看不到；转换主路有 CJK 门禁，这条旁路原先没有。
        body = txt.read_text(encoding="utf-8", errors="replace")
        if not body.strip():
            skip["empty"] += 1
            continue
        if textmetrics.cjk_ratio(body) < 0.05:
            skip["lowcjk"] += 1
            continue
        try:
            src_pdf = paths.safe_join(CORPUS, src_rel, must_exist=True)
            src_pdf = paths.ensure_no_link(src_pdf, root=CORPUS)
        except paths.UnsafePath:
            src_pdf = None                      # 源件已删/越界：无法核完整性，按原口径继续
        if src_pdf is not None:
            from mianjing_kb.ocr_pages import is_complete_text, staged_pdf, text_meta_path_for
            # 评审 T81：缺侧车（历史 OCR 件 / 未传 source_pdf 的调用）与"侧车说未完成"分开计——
            # 两者处置口径可以不同，混在一个 skipped 里就再也分不出来（docs/67 §3 T81）。
            if not text_meta_path_for(src_rel, ocr_root).is_file():
                if not allow_unverified:
                    skip["no_sidecar"] += 1
                    continue
                # 显式放行 = 回落旧口径（仅非空 + CJK + 源件存在），不再要求完整性；
                # 单独计数，供人工复核这批"无法证明完整"的件。
                skip["unverified"] += 1
            else:
                # #64 残余②：完整性校验要开 PDF，交给 pymupdf 的是私有副本
                with staged_pdf(src_pdf) as work_pdf:
                    complete = is_complete_text(src_rel, work_pdf, ocr_root)
                if not complete:
                    skip["incomplete"] += 1
                    continue
        p = plan.get(src_rel) or plan.get(rel)
        raw_hash = str((p or {}).get("doc_hash") or "")
        suffix = raw_hash[:8] if re.fullmatch(r"[0-9a-fA-F]{8,}", raw_hash) else ""
        if not suffix:
            try:
                src = paths.safe_join(CORPUS, src_rel, must_exist=True)
                src = paths.ensure_no_link(src, root=CORPUS)   # M19：读之前重查链接链
            except paths.UnsafePath:
                src = None
            if src is not None:
                # #64 残余③：页脚哈希按语料口径读（句柄级 no-follow，不给根就是裸路径读）
                suffix = hashing.sha256_file(src, root=CORPUS)[:8]
        if suffix:
            base_target = _target_md({"title": f"{stem}.md",
                                      "category": (p or {}).get("category", "题库"),
                                      "topic": (p or {}).get("topic") or "综合"})
            target = base_target.with_name(f"{base_target.stem}__{suffix}.md")
            target = paths.safe_join(MD_ROOT, target.relative_to(MD_ROOT))
            if target.exists():
                skip["has_md"] += 1
                continue
        else:
            # 无法归属（plan 无条目且源件已删）：同 stem 任何 md 已存在就不能区分，跳过
            # R6-35：stem 含 glob 元字符（[ ] ?）时模式失真，用 escape 后再判存在
            if any(MD_ROOT.rglob(glob.escape(stem) + "*.md")):
                skip["ambiguous"] += 1
                continue
            safe_stem = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", stem).strip(" .")[:80]
            if not safe_stem:
                skip["ambiguous"] += 1
                continue
            target = paths.safe_join(MD_ROOT, Path("题库") / "综合" / f"{safe_stem}.md")
        from mianjing_kb.kb.atomic import atomic_write_text
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, body, encoding="utf-8")
        made += 1
        print(f"[merge] {src_rel[:70]} -> {target.relative_to(MD_ROOT).as_posix()}")
    skipped = sum(skip.values())
    print(json.dumps({"new_md": made, "skipped": skipped, "skip_by_reason": skip},
                     ensure_ascii=False))
    return {"new_md": made, "skipped": skipped, "skip_by_reason": skip}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G1/G2 缺口补录驱动")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--convert", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only-pdf", action="store_true")
    ap.add_argument("--ocr-list", action="store_true")
    ap.add_argument("--merge-ocr", action="store_true")
    ap.add_argument("--allow-unverified-ocr", action="store_true",
                    help="评审 T81②：放行缺 .meta.json 侧车的 OCR 文本（单独计 unverified）")
    ap.add_argument("--rehash", action="store_true", help="给已完成但没带 hash 后缀的 md 补改名")
    args = ap.parse_args(argv)
    if args.limit < 0:
        ap.error("--limit 必须大于等于 0（0 表示不限制）")
    if args.plan:
        build_plan()
    if args.ocr_list:
        write_ocr_list()
    # 评审 T58：--convert/--rehash/--merge-ocr 会写 20-题库MD 派生树与 CONVERT_LOG 断点文件，
    # 必须与 reconvert / ocr_merge / intake 同口径持 kb 写锁（只读 --plan/--ocr-list 留锁外）；
    # 否则与持锁的 reconvert 抢同一目录、断点文件互相覆盖丢进度。
    if args.convert or args.rehash or args.merge_ocr:
        abort = False
        try:
            with wlock.write_lock("kb", tool="backfill_convert",
                                  build_dir=Path(config.DB_PATH).parent, target=config.DB_PATH):
                if args.convert:
                    convert(args.limit, args.only_pdf)
                if args.rehash:
                    rehash_existing()
                # 评审 T81：merge_ocr 前置条件不成立（根不是绝对路径）时返回 None → 退出 2
                if args.merge_ocr and merge_ocr(
                        allow_unverified=args.allow_unverified_ocr) is None:
                    abort = True
        except wlock.LockHeld as ex:
            print(json.dumps({"verdict": "ABORT", "why": str(ex),
                              "note": "另一个写库工具在跑；等它结束再重试"},
                             ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        if abort:
            return 2
    if not any(vars(args).values()):
        ap.print_help()
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
