# -*- coding: utf-8 -*-
"""切题金标标注表：make 生成 / build 校验并转 gold / agree 比对两份标注。

放在仓库 scripts/ 下运行。标注表含语料原文，在仓库内只允许写到 build/（gitignored）；
清单用 `kb chunk-holdout --out <新文件> --window-lines 200` 生成。

用法：
  python scripts/gold_sheets.py make  --manifest <清单.json> --sheets build/gold/a
  python scripts/gold_sheets.py build --manifest <清单.json> --sheets build/gold/a \\
      --out build/gold/holdout_v2.json --annotator <代号>
  python scripts/gold_sheets.py agree --manifest <清单.json> --sheets build/gold/a \\
      --other build/gold/b
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mianjing_kb import chunk_gold, chunk_regress, extract  # noqa: E402
from mianjing_kb.kb import config, db as kbdb  # noqa: E402

SHAPES = ("编号题库", "标题问答", "面经清单", "笔试卷", "教程叙述")
BEGIN, END = "==== 窗口开始（Q 只能标在窗口内）====", "==== 窗口结束（以下只可标 E）===="
ROW = re.compile(r"^([^|]*)\|\s*(\d+)\| ?(.*)$")
TOKEN = re.compile(r"^(Q|QN|QE|E)(?:@(\d+))?$")
HELP = """# 标记写在每行第一个 | 之前：
#   Q   题干起始行          E   该题答案的最后一个非空行
#   QN  题目，无答案        QE  题干和答案在同一行
#   @N  题干在该行正文里从 1 数的字符列；同一行多题必填且各不相同，如  QN@1 Q@23
#   同行多题且答案都在下方：都标 Q；E 先收最早那题，指定某题写 E@它的列号
# 换行后的新题开始前，前面的 Q 必须都已收尾。没标的行一律视为“不是题”。
# 标完后：填 shape，把 done 改成 yes。不要改 | 之后的内容。
"""


def _guard_sheets_dir(sheets: Path) -> None:
    """标注表含语料原文：在仓库内只允许写到 build/（.gitignore 已忽略）。"""
    target = sheets.resolve()
    try:
        rel = target.relative_to(REPO_ROOT.resolve())
    except ValueError:
        return  # 仓库外（临时目录/个人目录）不拦
    if not rel.parts or rel.parts[0] != "build":
        raise ValueError(
            f"--sheets {sheets} 位于仓库非 build/ 目录；标注表含语料原文，"
            "只允许放 build/（gitignored）或仓库外")


def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as ex:
        raise ValueError(f"读取清单失败：{path}: {ex}") from None
    except ValueError as ex:
        raise ValueError(f"清单不是合法 JSON：{path}: {ex}") from None
    docs = data.get("docs") if isinstance(data, dict) else None
    if not isinstance(docs, dict) or not docs:
        raise ValueError(f"清单缺少 docs 对象：{path}")
    return data


def load_text(conn, corpus: Path, meta: dict) -> list[str]:
    """读取管线文本；与清单指纹不符直接报错。"""
    dh = meta["doc_hash"]
    found = chunk_regress.resolve_text(conn, corpus, dh)
    if found is None:
        raise ValueError(f"{dh}: 找不到 md")
    try:
        text = extract.text_of(found[2])
    except Exception as ex:  # noqa: BLE001 —— 解析失败与指纹不符同样按坏表处理
        raise ValueError(f"{dh}: text_of 失败：{ex}") from None
    if text is None or chunk_gold._digest_text(text) != meta["text_sha256"]:
        raise ValueError(f"{dh}: 文本与清单不一致（原文或抽取逻辑已变）")
    return text.splitlines()


def render(meta: dict, lines: list[str], before: int, after: int) -> str:
    ws, we = meta.get("window_start_line"), meta.get("window_end_line")
    if not isinstance(ws, int) or not isinstance(we, int) or ws < 1 or we < ws:
        raise ValueError(f"{meta.get('doc_hash')}: 清单窗口缺失或非法（{ws}..{we}）")
    out = [f"# doc: {meta['doc_hash']}", f"# text_sha256: {meta['text_sha256']}",
           f"# shape:            （{'/'.join(SHAPES)}；程序猜测 {meta.get('doc_shape_guess')}，请自行判断）",
           "# done: no", HELP.rstrip()]
    for i in range(max(1, ws - before), min(len(lines), we + after) + 1):
        if i == ws:
            out.append(BEGIN)
        out.append(f"{'':8}|{i:6}| {lines[i - 1]}")
        if i == we:
            out.append(END)
    return "\n".join(out) + "\n"


def parse(sheet: str, meta: dict, lines: list[str]) -> tuple[str, list[dict]] | None:
    """返回 (shape, items)；done 不是 yes 返回 None；任何错误一次性列出。"""
    ws, we = meta["window_start_line"], meta["window_end_line"]
    header = dict(re.findall(r"^# (doc|text_sha256|shape|done):[ \t]*([^\s（]*)", sheet, re.M))
    if header.get("done", "").lower() != "yes":
        return None
    errs, items, open_qs, seen = [], [], [], set()
    if header.get("doc") != meta["doc_hash"] or header.get("text_sha256") != meta["text_sha256"]:
        errs.append("表头 doc/text_sha256 与清单不符")
    if header.get("shape") not in SHAPES:
        errs.append("shape 未填或不在可选值内")
    for row in sheet.split("\n"):
        m = None if row.startswith("#") or row in (BEGIN, END, "") else ROW.match(row.rstrip("\r"))
        if m is None:
            if row.strip() and not row.startswith("#") and row.rstrip("\r") not in (BEGIN, END):
                errs.append(f"无法解析的行：{row[:40]!r}")
            continue
        marks, no, text = m.group(1).split(), int(m.group(2)), m.group(3)
        if not 1 <= no <= len(lines) or text.rstrip() != lines[no - 1].rstrip():
            errs.append(f"{no}: 正文或行号被改动")
            continue
        if no in seen:
            errs.append(f"{no}: 行号重复")
            continue
        seen.add(no)
        for raw in marks:
            t = TOKEN.match(raw.upper())
            if not t:
                errs.append(f"{no}: 未知标记 {raw}")
                continue
            kind, col = t.group(1), t.group(2)
            if col is not None and int(col) < 1:
                errs.append(f"{no}: 列号必须 >= 1（{raw}）")
                continue
            if not text.strip():
                errs.append(f"{no}: 空行不能标记")
                continue
            if kind == "E":
                if not open_qs:
                    errs.append(f"{no}: E 前面没有未收尾的题")
                    continue
                if col is not None:  # E@列号：给同行多题里指定列号的那题收尾
                    hit = next((it for it in open_qs if it.get("q_col_start") == int(col)), None)
                    if hit is None:
                        errs.append(f"{no}: E@{col} 对不上未收尾的题的列号")
                        continue
                    open_qs.remove(hit)
                    hit["a_end_line"] = no
                else:  # 默认给最早未收尾的那题收尾（答案按阅读顺序结束）
                    open_qs.pop(0)["a_end_line"] = no
                continue
            # 换行后的新题开始前，上一行起的 Q 必须都已收尾；同一行多题允许同时未收尾
            stale = sorted({it["q_line_start"] for it in open_qs if it["q_line_start"] != no})
            errs += [f"{ln}: 缺 E 或应标 QN" for ln in stale]
            open_qs = [it for it in open_qs if it["q_line_start"] == no]
            if not ws <= no <= we:
                errs.append(f"{no}: 题干在窗口外")
                continue
            item = {"doc_hash": meta["doc_hash"], "q_line_start": no, "a_end_line": None,
                    "unit_type": "question", "is_question": 1}
            if col:
                item["q_col_start"] = int(col)
            if kind == "QE":
                item["a_end_line"] = no
            elif kind == "Q":
                open_qs.append(item)
            items.append(item)
    errs += [f"{ln}: 缺 E 或应标 QN" for ln in sorted({it["q_line_start"] for it in open_qs})]
    if any(i not in seen for i in range(ws, we + 1)):
        errs.append("窗口内有行被删除")
    by_line: dict[int, list] = {}
    for it in items:
        by_line.setdefault(it["q_line_start"], []).append(it.get("q_col_start"))
    errs += [f"{n}: 同一行多题须各带不同列号" for n, c in by_line.items()
             if len(c) > 1 and (None in c or len(set(c)) != len(c))]
    if errs:
        raise ValueError(f"{meta['doc_hash']}:\n  " + "\n  ".join(errs))
    return header["shape"], items


def _read_sheet(folder: Path, meta: dict, lines: list[str]):
    p = folder / f"{meta['doc_hash']}.txt"
    return parse(p.read_text(encoding="utf-8-sig"), meta, lines) if p.exists() else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="切题金标标注表：make / build / agree（docs/40 v2）")
    ap.add_argument("cmd", choices=["make", "build", "agree"])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--sheets", required=True, help="标注表目录")
    ap.add_argument("--other", help="agree：第二位标注者（或隔几天重标）的目录")
    ap.add_argument("--out", help="build：gold json 输出路径")
    ap.add_argument("--annotator", help="build 必填")
    ap.add_argument("--partial", action="store_true", help="build：允许有未完成文档（仅试算，不能过评分器）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--corpus-root", default=str(config.CORPUS_ROOT))
    ap.add_argument("--before", type=int, default=10)
    ap.add_argument("--after", type=int, default=300)
    args = ap.parse_args(argv)
    if args.before < 0 or args.after < 0:
        ap.error("--before / --after 不能为负")
    if args.cmd == "build" and not (args.out and args.annotator):
        ap.error("build 需要 --out 和 --annotator")
    if args.cmd == "build" and not args.annotator.strip():
        ap.error("build 的 --annotator 不能为空")
    if args.cmd == "agree" and not args.other:
        ap.error("agree 需要 --other")
    try:
        manifest = _load_manifest(Path(args.manifest))
    except ValueError as ex:
        print(f"[error] {ex}", file=sys.stderr)
        return 2
    docs = manifest["docs"]
    sheets = Path(args.sheets)
    other_dir = Path(args.other) if args.other else None
    if args.cmd == "make":
        try:
            _guard_sheets_dir(sheets)
        except ValueError as ex:
            print(f"[error] {ex}", file=sys.stderr)
            return 2
    if args.cmd == "agree" and other_dir is not None and other_dir.resolve() == sheets.resolve():
        print("[error] --other 与 --sheets 指向同一目录", file=sys.stderr)
        return 2
    manifest_bytes = Path(args.manifest).read_bytes()
    try:
        conn = sqlite3.connect(kbdb.ro_uri(Path(args.db)), uri=True)
    except sqlite3.Error as ex:
        print(f"[error] 只读打开库失败：{args.db}: {ex}", file=sys.stderr)
        return 2
    conn.row_factory = sqlite3.Row
    corpus = Path(args.corpus_root)

    errors, pending = [], []
    gold_docs, gold_items = {}, []
    hit = na = nb = same_end = compared = shape_diff = 0
    created = skipped = 0
    for dh, meta in sorted(docs.items()):
        if meta.get("empty_text"):
            # 空文本是零题负样本：没有窗口行可标，也不产标注表；build 时按清单字段直接收入。
            if args.cmd == "build":
                gold_docs[dh] = {
                    "status": "ok", "split": meta["split"], "doc_shape": "未知",
                    "md_sha256": meta["md_sha256"], "text_sha256": meta["text_sha256"],
                    "extractor_version": chunk_gold.EXTRACTOR_VERSION,
                    "normalizer_version": config.NORMALIZER_VERSION,
                    "window_start_line": None, "window_end_line": None, "empty_text": True}
            continue
        try:
            lines = load_text(conn, corpus, meta)
            if args.cmd == "make":
                sheets.mkdir(parents=True, exist_ok=True)
                p = sheets / f"{dh}.txt"
                if not p.exists():  # 已有的表可能填过，绝不覆盖
                    p.write_text(render(meta, lines, args.before, args.after),
                                 encoding="utf-8-sig", newline="\n")
                    created += 1
                else:
                    skipped += 1
                continue
            res = _read_sheet(sheets, meta, lines)
            if args.cmd == "agree":
                other = _read_sheet(other_dir, meta, lines) if other_dir is not None else None
                if res is None or other is None:
                    continue
                compared += 1
                a = {(i["q_line_start"], i.get("q_col_start")): i["a_end_line"] for i in res[1]}
                b = {(i["q_line_start"], i.get("q_col_start")): i["a_end_line"] for i in other[1]}
                both = a.keys() & b.keys()
                hit, na, nb = hit + len(both), na + len(a), nb + len(b)
                same_end += sum(a[k] == b[k] for k in both)
                diff = sorted({k[0] for k in a.keys() ^ b.keys()} | {k[0] for k in both if a[k] != b[k]})
                if res[0] != other[0]:
                    shape_diff += 1
                if diff or res[0] != other[0]:
                    print(f"{dh}: 分歧行 {diff}" + (f"；形态 {res[0]}≠{other[0]}" if res[0] != other[0] else ""))
                continue
            if res is None:
                pending.append(dh)
                continue
            gold_docs[dh] = {
                "status": "ok", "split": meta["split"], "doc_shape": res[0],
                "md_sha256": meta["md_sha256"], "text_sha256": meta["text_sha256"],
                "extractor_version": chunk_gold.EXTRACTOR_VERSION,
                "normalizer_version": config.NORMALIZER_VERSION,
                "window_start_line": meta["window_start_line"],
                "window_end_line": meta["window_end_line"]}
            gold_items += res[1]
        except ValueError as ex:
            errors.append(str(ex))
    conn.close()

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    if args.cmd == "make":
        print(f"[ok] 标注表：新建 {created} 张，已存在跳过 {skipped} 张 → {sheets}")
        return 0
    if args.cmd == "agree":
        if not (na or nb):
            print("没有两边都完成且含题目的文档", file=sys.stderr)
            return 1
        f1 = 2 * hit / (na + nb)
        end = same_end / hit if hit else 0.0
        print(f"{compared} 篇；起点一致性 F1={f1:.3f}（{na}/{nb} 题）；答案终点一致率={end:.3f}"
              + (f"；形态不一致 {shape_diff} 篇" if shape_diff else ""))
        return 0 if f1 >= 0.95 and end >= 0.90 and shape_diff == 0 else 1
    assert args.cmd == "build"
    if pending and not args.partial:
        print(f"还有 {len(pending)} 篇未标完：{', '.join(pending)}", file=sys.stderr)
        return 1
    out = Path(args.out)
    if out.exists():
        print(f"拒绝覆盖 {out}，请换版本号", file=sys.stderr)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(
        {"schema": chunk_gold.SCHEMA_VERSION, "annotation_kind": "gold",
         "coordinate": chunk_gold.COORDINATE, "boundary": chunk_gold.BOUNDARY,
         "annotator": args.annotator.strip(), "annotated_at": date.today().isoformat(),
         "partial": bool(pending), "manifest": Path(args.manifest).name,
         "manifest_sha256": chunk_regress._digest(manifest_bytes),
         "docs": gold_docs, "items": gold_items}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")
    print(f"{len(gold_docs)} 篇，{len(gold_items)} 题 → {out}" +
          ("（partial 试算集，不能用于验收评分）" if pending else ""))
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
