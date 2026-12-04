# -*- coding: utf-8 -*-
"""切题诊断 CLI（docs/61 T42）：离线部分的自检。"""
from mianjing_kb import chunk_diag as D


def test_norm_key_strips_space_and_case():
    assert D.norm_key("  What  Is\tJVM？ ") == "whatisjvm？"


def test_audit_items_counts_weak_and_tail():
    items = [
        {"q": "什么是 JVM 的类加载？", "a": "分五步。", "conf": "high", "qtype": "八股"},
        {"q": "目录", "a": "", "conf": "low", "qtype": "八股"},
    ]
    rows, f = D.audit_items(items, {"什么是jvm的类加载？"})
    assert f["weak"] == 1 and f["a_empty"] == 1
    assert rows[0]["new_only"] is False and rows[1]["new_only"] is True


def test_self_check_passes():
    assert D.cmd_self_check(None) == 0


def test_cli_parses_subcommands():
    ap = D.build_parser()
    ns = ap.parse_args(["diag", "--kb", "k.db", "--corpus", "md", "--tag", "x"])
    assert ns.cmd == "diag" and ns.tag == "x" and callable(ns.func)
    ns = ap.parse_args(["ablate", "--kb", "k.db", "--corpus", "md", "--rules", "标题探针"])
    assert ns.rules == "标题探针"


# ---- regress-diff 必须把丢题/新增弱题变成非零退出码 ----

MD = "1. 什么是 JVM？\n\n虚拟机。\n"


class _SameAsCurrent:
    @staticmethod
    def chunk_v2(text):
        return D.C.chunk_v2(text)


class _LosesQuestion:
    @staticmethod
    def chunk_v2(text):
        return {"items": [{"q": "什么是 JVM？", "a": "虚拟机。"},
                          {"q": "说说 GC？", "a": "垃圾回收。"}]}


def _args(tmp_path):
    import types
    return types.SimpleNamespace(out=str(tmp_path), baseline_rev=None, baseline_file=None)


def test_regress_diff_nonzero_on_lost_question(tmp_path, monkeypatch, capsys):
    """基线有而当前没有的题 = 丢题，必须退出码 1（否则脚本/CI 拿不到失败信号）。"""
    monkeypatch.setattr(D, "load_baseline_chunker", lambda a: _LosesQuestion)
    monkeypatch.setattr(D, "iter_docs", lambda a: [("h1", "a.md", MD, [])])
    assert D.cmd_regress_diff(_args(tmp_path)) == 1
    assert '"lost": 1' in capsys.readouterr().out


def test_regress_diff_zero_when_identical(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "load_baseline_chunker", lambda a: _SameAsCurrent)
    monkeypatch.setattr(D, "iter_docs", lambda a: [("h1", "a.md", MD, [])])
    assert D.cmd_regress_diff(_args(tmp_path)) == 0
