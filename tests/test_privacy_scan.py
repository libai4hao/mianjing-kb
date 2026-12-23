# -*- coding: utf-8 -*-
"""privacy_scan 规则与豁免标注的单元测试。"""

from mianjing_kb import privacy_scan as ps  # noqa: E402


def _hits(tmp_path, monkeypatch, rel, text):
    monkeypatch.setattr(ps, "REPO", tmp_path)
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return ps.scan([rel])


def test_abs_path_and_secret_are_flagged(tmp_path, monkeypatch):
    hits = _hits(tmp_path, monkeypatch, "a.py", 'P = r"D:\\Project\\x"\nKEY = "sk-' + "a" * 24 + '"\n')  # privacy-scan: allow 合成测试数据
    rules = {h["rule"] for h in hits}
    assert "abs_path" in rules and "secret" in rules


def test_allow_marker_skips_line(tmp_path, monkeypatch):
    """评审 T60：豁免只在测试/文档/评测数据内有效，这里用 tests/ 下的路径。"""
    hits = _hits(tmp_path, monkeypatch, "tests/b.py",
                 'phone = "13812345678"  # privacy-scan: allow 合成\n')
    assert hits == []


def test_allow_marker_rejected_in_product_code(tmp_path, monkeypatch):
    """评审 T60：产品代码里不许靠行内豁免放行——否则"加一行注释就让门禁变绿"。

    修复前 `mianjing_kb/`、`scripts/` 里同样能用 allow 跳过规则。
    """
    hits = _hits(tmp_path, monkeypatch, "mianjing_kb/x.py",
                 'phone = "13812345678"  # privacy-scan: allow 想混过去\n')
    assert [h["rule"] for h in hits] == ["allow_outside_scope"]


def test_allow_marker_allowed_in_docs_markdown(tmp_path, monkeypatch):
    assert _hits(tmp_path, monkeypatch, "docs/x.md",
                 '电话 13812345678  # privacy-scan: allow 文档示例\n') == []
    assert _hits(tmp_path, monkeypatch, "README.md",
                 '电话 13812345678  # privacy-scan: allow 根级说明\n') == []


def test_noreply_github_mail_is_fine(tmp_path, monkeypatch):
    hits = _hits(tmp_path, monkeypatch, "c.md", "作者 <libai4hao@users.noreply.github.com>\n")
    assert hits == []


def test_placeholder_is_fine(tmp_path, monkeypatch):
    hits = _hits(tmp_path, monkeypatch, "d.md", "语料根：<CORPUS_ROOT>\\20-题库MD\n")
    assert hits == []


def test_abs_path_any_drive_not_just_whitelist(tmp_path, monkeypatch):
    hits = _hits(tmp_path, monkeypatch, "e.md",
                 "临时目录：D:\\tmp\\x\n输出：E:\\work\\out\\a.log\n")  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in hits] == ["abs_path", "abs_path"]


def test_abs_path_single_segment_and_custom_dir(tmp_path, monkeypatch):
    """带盘符就够：D: 下自定义目录、系统目录都不再靠目录白名单才命中。"""
    hits = _hits(tmp_path, monkeypatch, "f.md",
                 "语料放在 D:\\corpus\n工具在 C:\\Program Files\\PowerShell\n")  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in hits] == ["abs_path", "abs_path"]




def test_scan_staged_reads_index_blob(tmp_path, monkeypatch):
    """--staged 判的是将要提交的 blob：工作区改干净也不能绕过。"""
    monkeypatch.setattr(ps, "REPO", tmp_path)
    (tmp_path / "h.py").write_text("clean\n", encoding="utf-8")
    monkeypatch.setattr(ps, "_staged_text",
                        lambda rel: 'KEY = "sk-' + "a" * 24 + '"\n')  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in ps.scan(["h.py"], staged=True)] == ["secret"]
    assert ps.scan(["h.py"]) == []          # 非 staged 仍按工作区（干净）


def test_scan_staged_size_checked_before_reading_blob(tmp_path, monkeypatch):
    """M17：暂存的巨大 blob 必须先按大小拦下，不能先整块读进内存再报 oversize。"""
    monkeypatch.setattr(ps, "REPO", tmp_path)
    (tmp_path / "big.py").write_text("clean\n", encoding="utf-8")
    monkeypatch.setattr(ps, "_staged_size", lambda rel: ps.SIZE_LIMIT + 1)
    monkeypatch.setattr(ps, "_staged_text",
                        lambda rel: (_ for _ in ()).throw(AssertionError("超限时不得读 blob")))
    hits = ps.scan(["big.py"], staged=True)
    assert [h["rule"] for h in hits] == ["oversize"]
    assert "字节" in hits[0]["text"]


def test_scan_reports_skipped_files(tmp_path, monkeypatch):
    """跳过的文件必须有账：否则"扫了 0 个"也会被当成干净。"""
    monkeypatch.setattr(ps, "REPO", tmp_path)
    (tmp_path / "big.py").write_text("x" * (600 * 1024), encoding="utf-8")
    (tmp_path / "img.png").write_text("x", encoding="utf-8")
    stats = {}
    hits = ps.scan(["big.py", "img.png"], stats=stats)
    assert [h["rule"] for h in hits] == ["oversize"]   # 第六轮回归：超限=命中，不再是"干净"
    whys = {s["file"]: s["why"] for s in stats["skipped"]}
    assert "非文本" in whys["img.png"]


# ---------- 第六轮审查回归（候选 R6-1/R6-2/R6-28/R6-10） ----------

def test_staged_scans_worktree_deleted_file(tmp_path, monkeypatch):
    """P0 回归：暂存了含密钥文件后删掉工作区副本，仍必须按 index blob 判定。"""
    monkeypatch.setattr(ps, "REPO", tmp_path)
    monkeypatch.setattr(ps, "_staged_text",
                        lambda rel: 'KEY = "sk-' + "b" * 24 + '"\n')  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in ps.scan(["gone.py"], staged=True)] == ["secret"]


def test_staged_size_judged_by_blob_not_worktree(tmp_path, monkeypatch):
    """P0 回归：暂存 blob 很小、工作区（未暂存）填到 512KB 以上，不能借工作区体积逃逸。"""
    monkeypatch.setattr(ps, "REPO", tmp_path)
    (tmp_path / "big.py").write_text("x" * (600 * 1024), encoding="utf-8")
    monkeypatch.setattr(ps, "_staged_text",
                        lambda rel: 'KEY = "sk-' + "c" * 24 + '"\n')  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in ps.scan(["big.py"], staged=True)] == ["secret"]


def test_oversize_blocks(tmp_path, monkeypatch):
    """超限文件必须命中（exit 1）而不是静默跳过：把文件填大不应等于绕过全部规则。"""
    monkeypatch.setattr(ps, "REPO", tmp_path)
    (tmp_path / "huge.md").write_text("x" * (600 * 1024), encoding="utf-8")
    assert [h["rule"] for h in ps.scan(["huge.md"])] == ["oversize"]


def test_mobile_variants_flagged(tmp_path, monkeypatch):
    hits = _hits(tmp_path, monkeypatch, "g.md",
                 "+86 138 1234 5678\n138-1234-5678\n8613812345678\n")  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in hits] == ["cn_mobile", "cn_mobile", "cn_mobile"]


def test_unc_path_flagged_cjk_rel_not(tmp_path, monkeypatch):
    hits = _hits(tmp_path, monkeypatch, "h.md",
                 "网络盘：\\\\SRV01\\share\\x.md\n"  # privacy-scan: allow 合成测试数据
                 "11-面经与真题\\11.3-专题\n")
    assert [h["rule"] for h in hits] == ["unc_path"]


def test_jsonl_and_csv_are_scanned(tmp_path, monkeypatch):
    """TEXT_EXT 缺 .jsonl/.csv：真实语料清单曾整体漏扫。"""
    hits = _hits(tmp_path, monkeypatch, "a.jsonl",
                 '{"k": "sk-' + "d" * 24 + '"}\n')  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in hits] == ["secret"]
    hits = _hits(tmp_path, monkeypatch, "b.csv", "x,D:\\tmp\\y\n")  # privacy-scan: allow 合成测试数据
    assert [h["rule"] for h in hits] == ["abs_path"]


def test_staged_text_survives_invalid_utf8_blob(monkeypatch):
    """R6-46：暂存 blob 含非法 UTF-8 字节时，旧实现严格解码直接 UnicodeDecodeError
    炸穿 pre-commit。修复后按 errors="replace" 解码（与工作区路径同口径），
    ASCII 密钥连段不因此断开，照常命中。"""
    raw = (b'KEY = "sk-' + b"d" * 24 + b'"\n'
           + "注释里带非UTF8字节 ".encode("utf-8") + b"\xb4\xda\xce\xf1\n")  # privacy-scan: allow 合成测试数据
    class R:
        returncode, stdout, stderr = 0, raw, b""
    monkeypatch.setattr(ps.subprocess, "run", lambda cmd, **kw: R())
    text = ps._staged_text("x.py")
    assert text and "sk-" in text and "\ufffd" in text
    assert [h["rule"] for h in ps.scan(["x.py"], staged=True)] == ["secret"]


# ---------- 评审 T60 回归（部分落地） ----------

def test_new_secret_shapes_are_flagged(tmp_path, monkeypatch):
    """T60：GitHub PAT / Slack / Google API key / 私钥块原先漏检，补齐后必须命中。"""
    lines = [
        'GH = "ghp_' + "a" * 30 + '"',        # privacy-scan: allow 合成测试数据
        'SLACK = "xoxb-1234567890-abcdef"',   # privacy-scan: allow 合成测试数据
        'GKEY = "AIza' + "b" * 35 + '"',      # privacy-scan: allow 合成测试数据
        "-----BEGIN RSA PRIVATE KEY-----",    # privacy-scan: allow 合成测试数据
    ]
    hits = _hits(tmp_path, monkeypatch, "f.py", chr(10).join(lines))
    assert [h["rule"] for h in hits] == ["secret"] * 4


def test_allow_lines_are_counted(tmp_path, monkeypatch):
    """T60：豁免行计数进 stats（--json / CI 可断言），不再"无审计痕迹"。"""
    rel = "tests/g.py"                       # T60 收窄后豁免只在 tests/docs/eval/.md 内有效
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('phone = "13812345678"  # privacy-scan: allow 合成' + chr(10), encoding="utf-8")
    monkeypatch.setattr(ps, "REPO", tmp_path)
    stats: dict = {}
    assert ps.scan([rel], stats=stats) == []
    assert stats.get("allow_lines") == 1


def test_hash_pins_not_mistaken_for_mobile(tmp_path, monkeypatch):
    """依赖锁里的 `--hash=sha256:<hex>`：十六进制里连续 11 位数字会被当成手机号
    （`requirements.runtime.lock.txt` 实测命中 3 行）。哈希钉要剥掉，裸十六进制不剥。"""
    # 构造一段含连续 11 位数字的十六进制（不写字面量，否则本文件自己先被门禁命中）
    digits = "1" + "38" + "1" + "2345678"
    digest = (("ab" * 20) + digits + ("cd" * 6) + "ee")[:64]
    lock = ("pkg==1.0 \\" + chr(10) + "    --hash=sha256:" + digest + chr(10)
            + "anchor = sha256:" + digest + chr(10))
    assert _hits(tmp_path, monkeypatch, "requirements.x.lock.txt", lock) == []

    # 同样的数字连串出现在普通文本（不是哈希钉）里仍要命中，别把口子开成"带 sha256: 就放过"
    plain = "id=" + digest + chr(10)
    assert [h["rule"] for h in _hits(tmp_path, monkeypatch, "plain.txt", plain)] == ["cn_mobile"]


def test_json_hash_fields_not_mistaken_for_mobile(tmp_path, monkeypatch):
    """JSON 评测清单的 doc_hash（16 位十六进制）可能含 11 位连续数字（holdout_seed_v2.json 实测）：
    只剥固定哈希字段的值与十六进制对象键；正文/普通 JSON 字段里的同一串仍要命中。"""
    digits = "1" + "58" + "1" + "2345678"          # 11 位，形态像手机号
    dh = "ab" + digits + "cde"                     # 2+11+3 = 16 位十六进制
    manifest = ('{\n "docs": {\n  "' + dh + '": {\n   "doc_hash": "' + dh + '",\n'
                '   "text_sha256": "' + "ab_" * 15 + 'ab"\n  }\n }\n}\n')
    assert _hits(tmp_path, monkeypatch, "eval/chunk_gold/holdout_seed_v2.json", manifest) == []
    assert [h["rule"] for h in _hits(tmp_path, monkeypatch, "plain.txt", "id=" + dh + "\n")] == ["cn_mobile"]
    assert [h["rule"] for h in _hits(tmp_path, monkeypatch, "eval/other.json",
                                      '{"note": "' + dh + '"}\n')] == ["cn_mobile"]
