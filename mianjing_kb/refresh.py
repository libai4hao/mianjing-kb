# -*- coding: utf-8 -*-
"""refresh：检索库影子重建 + G1-G5/G8/G10 门禁 + 原子切换（docs/15 §2.1 / K1，2026-11-17 落地）。

流程：
  1. 运行锁：统一使用 OS advisory lock（kb + online，由 kb/wlock 管理）；进程崩溃自动释放，
     不再维护独立的 refresh.lock 文件
  2. 影子重建：build_db.build(out_db=BUILD/面经库_shadow.db)
  3. 向量：默认 auto——先校验 vec0 结构、题目/元数据对齐、孤儿向量与
     `vec_meta.question_set_hash`；匹配才 copy_vec，`vec_schema_old / vec_meta_missing /
     vec_set_mismatch` 自动 reembed；`--copy-vec` 显式拷贝失败即中止。
     `--reembed` 强制重嵌入，并要求向量数 == 题目数
  4. 门禁：G1-G5 + G8 + G10 全部实跑；硬门只认 PASS，未知状态直接判失败
  5. 完整性：切换前 quick_check 影子；切换后再 quick_check + 行数比对，不一致自动从快照回滚
  6. 快照：SQLite backup API（ro 连接），能拿到 WAL 里已提交未 checkpoint 的数据；
     copy2 只拷主文件，会做出一份过时备份
  7. 切换：os.replace 同卷原子；成功后再清旧库侧车（失败只告警，不再谎报"线上未动"）
  8. 收尾：只有切换成功才清理旧快照（按文件名时间戳排序，不用 mtime）

用法：
    python -m mianjing_kb.refresh               # 影子重建 → 自动 copy/reembed → G1-G5+G8+G10 → 通过才切换
    python -m mianjing_kb.refresh --reembed     # 影子重建后强制重跑向量化（题集结构变更后）
    python -m mianjing_kb.refresh --copy-vec    # 强制拷向量；结构/指纹不匹配则中止
    python -m mianjing_kb.refresh --swap-only   # 只重试切换（os.replace 被占用失败后用）
    python -m mianjing_kb.refresh --accept-golden-regression "<原因>"  # 有意改检索口径时显式放行 G9 回归门（留痕）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.kb import config, db as kbdb, wlock  # noqa: E402
from mianjing_kb import golden_regress as GR  # noqa: E402
from mianjing_kb import quality_rules as qrules  # noqa: E402

SHADOW_NAME = "面经库_shadow.db"
ONLINE_NAME = "面经库.db"
ROLLBACK_DIR = "rollback"      # 切换前把线上库留一份，给回滚窗口
ROLLBACK_KEEP = 3              # 只留最近 3 份，避免把盘塞满
KB_LOCK_WAIT_SEC = 10          # 等别的写库工具让路的上限；超时就放弃，不硬抢
LOG_NAME = "refresh_log.jsonl"
ERROR_LOG_DIR = "logs"         # T4：完整 traceback 落 build/logs/errors-YYYY-MM-DD.log
ERROR_LOG_KEEP_DAYS = 30       # 只留 30 天
REQUIRED_GATES = ("G1", "G2", "G3", "G4", "G5", "G8", "G9", "G10")
KNOWN_STATES = ("PASS", "WARN", "FAIL", "SKIP")
PUBLISH_MANIFEST = "shadow_publish.json"
PUBLISH_HISTORY_DIR = Path("manifests") / "refresh"
REPO_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_MIN_RECALL = 0.40      # G9 绝对兜底线；相对上次发布的回归由 golden_regress 逐条 paired 判定。
# 注：0.6023（2026-12-15）与 0.5341（2026-12-19）不是同一份金标口径——12-18/19 做过隐藏期望重锚与
# 可见性收紧，历史数字只作时点记录，回归基线一律以 build/golden_baseline.json 为准。
SHRINK_MAX_ANSWER_LOST = 0    # 共有题里非修复导致的「答案变空」上限（条）；样本 >= SHRINK_MIN_SAMPLE 时生效
# 发布缩量保护（2026-12-16 复核 P1）：新旧检索库对比的阈值；样本量 < SHRINK_MIN_SAMPLE 时只报不判，
# 避免小库/测试夹具被比例阈值放大成误报。
SHRINK_MAX_DROP_RATIO = 0.02        # 题目数降幅超过 2% → FAIL
SHRINK_MAX_ANSWER_SHRINK_RATIO = 0.01  # 共有题里答案明显变短（<60% 原长或变空）超过 1% → FAIL
SHRINK_ANSWER_KEEP_RATIO = 0.6
SHRINK_MIN_SAMPLE = 50
# G9 回归门：基线 = 上次成功发布时的逐条 Recall@5（见 golden_regress.py）。
GOLDEN_BASELINE_DIR = "golden_baselines"   # 每次发布留一份历史基线，供阈值回放/复盘
GOLDEN_BASELINE_KEEP = 10
GOLDEN_PENDING_NAME = "golden_baseline_pending.json"  # G9 WARN 导致滚动基线未更新时留痕，PASS 后清除
ACCEPT_REASON_MIN_LEN = 8                  # --accept-golden-regression 的原因至少 8 个字符


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _publish_history_path(build_dir: Path, build_id: str) -> Path:
    return Path(build_dir) / PUBLISH_HISTORY_DIR / f"{build_id}.json"


def _sidecars(p: Path) -> tuple[Path, Path]:
    return Path(str(p) + "-wal"), Path(str(p) + "-shm")


def _ro_uri(p: Path) -> str:
    return kbdb.ro_uri(p)


def _quick_check(p: Path) -> str:
    """PRAGMA quick_check（只读打开，不改库）。返回 'ok' 或问题描述。"""
    con = sqlite3.connect(_ro_uri(p), uri=True)
    try:
        return str(con.execute("PRAGMA quick_check").fetchone()[0])
    finally:
        con.close()


def _counts(p: Path) -> dict:
    """行数快照：questions / doc_contents / vec_questions（无向量表记 None）。"""
    con = sqlite3.connect(_ro_uri(p), uri=True)
    try:
        out = {}
        for t in ("questions", "doc_contents"):
            try:
                out[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:
                out[t] = None
        try:
            # vec0 是虚拟表，必须加载 sqlite-vec 才能 COUNT；否则会误判"无向量表"
            import sqlite_vec
            con.enable_load_extension(True)
            sqlite_vec.load(con)
            con.enable_load_extension(False)
        except Exception:                                  # noqa: BLE001 —— 没装扩展时按无表处理
            pass
        try:
            out["vec_questions"] = con.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0]
        except sqlite3.OperationalError:
            out["vec_questions"] = None
        return out
    finally:
        con.close()


def _cleanup(shadow: Path) -> list[str]:
    """删影子及其侧车；返回删不掉的项（调用方决定是否中止）。"""
    notes = []
    for p in (shadow, *_sidecars(shadow)):
        try:
            p.unlink(missing_ok=True)
        except OSError as ex:
            notes.append(f"{p.name}: {type(ex).__name__}")
    return notes


def _snapshot_path(d: Path, stem: str) -> Path:
    """生成不覆盖已有快照的唯一路径：微秒时间戳；撞名（同一微秒/时钟冻结）则顺延 1µs。

    文件名保持 `{stem}-YYYYMMDD-HHMMSS-ffffff.db` 单一格式，`_snapshot_gc` 按名字
    字典序倒排仍等于时间序；时间用 UTC，避免本地时区/夏令时回拨破坏时间序。
    """
    now = datetime.now(timezone.utc)
    for _ in range(10000):
        dst = d / f"{stem}-{now.strftime('%Y%m%d-%H%M%S-%f')}.db"
        if not dst.exists():
            return dst
        now += timedelta(microseconds=1)
    raise RuntimeError(f"无法为快照生成唯一文件名：{stem}")


def _cleanup_snapshot_tmps(d: Path, stem: str) -> int:
    """回收崩溃残留的 `<快照>.db.tmp` 及其侧车（只清超过龄期的，避免并发刷新互删临时文件）。"""
    return kbdb._cleanup_stale_tmp_files(d, f"{stem}-*.db.tmp*")


def _snapshot(online: Path) -> Path | None:
    """切换前快照线上库：SQLite backup API（ro 连接），WAL 里已提交数据也会带上。

    copy2 只复制主文件，-wal 里的数据会丢，做出来的"回滚备份"是不可靠的。

    评审 M7：先写 `<快照>.tmp`，`quick_check` 通过才改名成正式快照；备份中途失败或
    校验不过就把临时文件删掉并抛错。旧实现直接写正式文件名、既不校验也不清理——
    一旦 backup 只写了一半，`_restore` 会拿这份半成品覆盖线上库。

    评审 P2-04：快照名精确到微秒且不覆盖已有文件（`_snapshot_path`），同一秒内连续
    两次发布各留各的回滚点。
    """
    if not online.exists():
        return None
    d = online.parent / ROLLBACK_DIR
    d.mkdir(parents=True, exist_ok=True)
    _cleanup_snapshot_tmps(d, online.stem)
    dst = _snapshot_path(d, online.stem)
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        src = sqlite3.connect(_ro_uri(online), uri=True)
        dst_con = sqlite3.connect(str(tmp))
        try:
            src.backup(dst_con)
            dst_con.commit()
        finally:
            dst_con.close()
            src.close()
        state = _quick_check(tmp)
        if state != "ok":
            raise RuntimeError(f"快照完整性校验失败：{state}")
        os.replace(tmp, dst)
        return dst
    except BaseException:
        for p in (tmp, *_sidecars(tmp)):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _snapshot_gc(online: Path, keep: int = ROLLBACK_KEEP) -> list[str]:
    """只保留最近 keep 份快照；按文件名里的时间戳排序（mtime 会被复制继承，不可靠）。

    只在切换成功之后调用——切换失败时旧快照是唯一的回滚依据，不能删。
    """
    d = online.parent / ROLLBACK_DIR
    if not d.exists():
        return []
    files = sorted(d.glob(f"{online.stem}-*.db"), key=lambda p: p.name, reverse=True)
    removed = []
    for p in files[keep:]:
        try:
            p.unlink(missing_ok=True)
            removed.append(p.name)
        except OSError:
            pass
    _cleanup_snapshot_tmps(d, online.stem)
    return removed


def _remove_sidecars(online: Path) -> list[str]:
    """清理被废弃旧库的 -wal/-shm；返回失败列表，由调用方决定是否视为回滚失败。"""
    warns = []
    for p in _sidecars(online):
        try:
            p.unlink(missing_ok=True)
        except OSError as ex:
            warns.append(f"{p.name}: {type(ex).__name__}: {ex}")
    return warns


def _checkpoint_online(online: Path) -> str | None:
    """把旧线上库 WAL 里已提交的帧落回主文件；成功返回 None，失败返回原因。

    切换前必须先做：侧车要在 `os.replace` 之前清掉（见切换处注释），而直接删 -wal 会把
    还没 checkpoint 的已提交帧一起丢掉——万一切换失败，旧线上库就少数据了。先 checkpoint
    再删，删掉的侧车里就没有任何有效数据。
    """
    if not online.exists() or not any(p.exists() for p in _sidecars(online)):
        return None          # 没有侧车就不必读写旧库（线上库常见状态，避免无谓的写打开）
    try:
        con = sqlite3.connect(str(online))
        try:
            row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            con.close()
    except sqlite3.Error as ex:
        return f"{type(ex).__name__}: {ex}"
    if row and int(row[0] or 0):
        return "WAL 正被其他连接占用，checkpoint 未完成"
    return None


def _remove_shadow_sidecars(shadow: Path) -> list[str]:
    """只清影子的侧车（--swap-only 保留影子的主文件）。"""
    notes = []
    for p in _sidecars(shadow):
        try:
            p.unlink(missing_ok=True)
        except OSError as ex:
            notes.append(f"{p.name}: {type(ex).__name__}")
    return notes


def _checkpoint_shadow(shadow: Path) -> str | None:
    """把影子 WAL 落回主文件：发布清单的 sha256 必须对应可替换的单文件。

    2026-12-22 评审 P1-10：旧实现不检查 `wal_checkpoint` 的返回值——busy（影子库上还有
    别的连接）时已提交帧仍留在 `-wal` 侧车里，主文件并不完整，清单 sha256 却照记不误；
    随后 `os.replace` 只搬主文件，侧车成为孤儿，只在 WAL 里的内容（典型是刚 reembed 的
    向量）静默丢失。成功返回 None，失败返回原因（与 `_checkpoint_online` 同口径）。
    """
    try:
        con = sqlite3.connect(str(shadow))
        try:
            row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            con.commit()
        finally:
            con.close()
    except sqlite3.Error as ex:
        return f"{type(ex).__name__}: {ex}"
    if row and int(row[0] or 0):
        return "影子库 WAL 正被其他连接占用，checkpoint 未完成"
    return None


def _db_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _schema_version(p: Path) -> str | None:
    con = sqlite3.connect(_ro_uri(p), uri=True)
    try:
        try:
            row = con.execute("SELECT name FROM schema_version ORDER BY rowid DESC LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            return None
        return str(row[0]) if row else None
    finally:
        con.close()


def _vec_state(p: Path) -> tuple[int, str | None]:
    """返回 (向量行数, question_set_hash)；无 vec0/无表时按 0/None 处理。"""
    con = sqlite3.connect(_ro_uri(p), uri=True)
    try:
        try:
            import sqlite_vec
            con.enable_load_extension(True)
            sqlite_vec.load(con)
            con.enable_load_extension(False)
        except Exception:
            return 0, None
        try:
            n = int(con.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0])
        except sqlite3.OperationalError:
            return 0, None
        try:
            row = con.execute(
                "SELECT value FROM vec_meta WHERE key='question_set_hash'").fetchone()
            return n, (str(row[0]) if row else None)
        except sqlite3.OperationalError:
            return n, None
    finally:
        con.close()


def _vec_meta(p: Path) -> dict[str, str]:
    """读 vec_meta（模型/维度等）；表不存在或扩展不可用时返回空。"""
    con = sqlite3.connect(_ro_uri(p), uri=True)
    try:
        try:
            import sqlite_vec
            con.enable_load_extension(True)
            sqlite_vec.load(con)
            con.enable_load_extension(False)
        except Exception:
            return {}
        try:
            return {str(r[0]): str(r[1]) for r in con.execute("SELECT key,value FROM vec_meta")}
        except sqlite3.OperationalError:
            return {}
    finally:
        con.close()


def _file_content_identity(p: Path) -> dict:
    """文件内容指纹：SHA-256 + 字节数；不依赖 mtime/size 是否被同步工具保留。"""
    h = hashlib.sha256()
    size = 0
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return {"sha256": h.hexdigest(), "size_bytes": size, "algorithm": "sha256"}


def _sidecar_state(p: Path) -> dict:
    out = {}
    for suffix in ("-wal",):
        sp = Path(str(p) + suffix)
        try:
            if sp.stat().st_size <= 0:
                continue
            out[suffix] = _file_content_identity(sp)
        except OSError:
            continue
    return out


def _gate_input_identities(build_dir: Path) -> dict:
    """门禁的非库输入指纹（评审 2026-12-18）：skip_log / retire_log / 台账源库。

    这些输入可变且直接决定 G1/G5 的豁免与留痕判定；发布凭证必须绑定内容哈希，
    --swap-only 复验时任一内容变化即拒绝复用旧 PASS（只看 size/mtime 会被保留时间戳的
    替换或同尺寸改写绕过）。SQLite 记主库 + WAL 内容哈希。
    """
    inputs = {}
    for name, p in (("skip_log", Path(config.META_DIR) / "skip_log.json"),
                    ("retire_log", Path(build_dir) / "retire_log.csv"),
                    ("kb_db", Path(config.DB_PATH))):
        try:
            item = _file_content_identity(p)
            if name == "kb_db":
                sidecars = _sidecar_state(p)
                if sidecars:
                    item["sidecars"] = sidecars
            inputs[name] = item
        except OSError:
            inputs[name] = {"missing": True, "algorithm": "sha256"}
    return inputs


def _golden_summary(gates: list[dict]) -> dict:
    """发布清单里的 G9 摘要：召回、通道、回归比较结果、放行原因；不含逐条明细。"""
    g9 = next((g for g in gates if g.get("id") == "G9"), {})
    return {k: v for k, v in (g9.get("detail") or {}).items()
            if k not in ("per_query", "refusal_snapshot")}


def _save_golden_baseline(build_dir: Path, gates: list[dict], note: str) -> str | None:
    """发布成功后把本次 G9 逐条结果写成新基线，并留一份历史；失败只返回告警文本，不影响已完成的发布。"""
    g9 = next((g for g in gates if g.get("id") == "G9"), {})
    d = g9.get("detail") or {}
    per_query = d.get("per_query")
    state = g9.get("state")
    if state == "WARN" and per_query:
        # 保守策略：WARN 时保留旧滚动基线，但不能静默——落一份待处理事件，下一次 G9 PASS
        # 发布更新基线时自动清除，避免旧快照长期生效却无人看到。
        warnings = list(g9.get("warns") or d.get("regression_warnings") or [])
        pending = {
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "state": state,
            "mode": d.get("mode"),
            "golden_sha256": d.get("golden_sha256"),
            "warnings": warnings,
            "note": ("G9 WARN 时滚动基线保持旧快照，待 G9 PASS 发布后自动更新并清除本文件；"
                     "如为锚点失效需运行 seed_golden_baseline.py --rebase-anchor 重建"),
        }
        try:
            _atomic_write_json(build_dir / GOLDEN_PENDING_NAME, pending)
        except OSError as ex:
            return f"G9 状态 WARN，滚动基线未更新（待处理事件写入失败：{ex}）"
        return f"G9 状态 WARN，滚动基线未更新（待处理事件：{GOLDEN_PENDING_NAME}）"
    if state != "PASS" or not per_query:
        return "G9 无逐条结果，回归基线未更新"
    try:
        refusal = d.get("refusal_snapshot")
        GR.save_baseline(build_dir / GR.DEFAULT_BASELINE_NAME, per_query,
                         d.get("mode") or "kw", note=note, golden_sha=d.get("golden_sha256"),
                         refusal=refusal)
        hist = build_dir / GOLDEN_BASELINE_DIR
        GR.save_baseline(hist / f"golden_baseline-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json",
                         per_query, d.get("mode") or "kw", note=note,
                         golden_sha=d.get("golden_sha256"), refusal=refusal)
        for old in sorted(hist.glob("golden_baseline-*.json"))[:-GOLDEN_BASELINE_KEEP]:
            old.unlink(missing_ok=True)
        (build_dir / GOLDEN_PENDING_NAME).unlink(missing_ok=True)
    except Exception as ex:  # noqa: BLE001 —— 切换已成功，基线写失败只降级为告警
        return f"G9 回归基线写入失败：{type(ex).__name__}: {str(ex)[:120]}"
    return None


def _write_publish_manifest(build_dir: Path, shadow: Path, gates: list[dict]) -> Path:
    """门禁通过后写发布清单；--swap-only 只认这份清单，不认"文件存在"。"""
    why = _checkpoint_shadow(shadow)
    if why:
        # 清单的 db_sha256 必须对应"可替换的单文件"：checkpoint 没落干净就不能发凭证。
        raise RuntimeError(f"影子库 WAL 无法落回主文件，拒绝写发布清单：{why}")
    vec_count, qhash = _vec_state(shadow)
    counts = _counts(shadow)
    gate_ids = [str(g.get("id")) for g in gates]
    if not set(REQUIRED_GATES).issubset(gate_ids):
        raise RuntimeError(f"门禁缺项，不能写发布清单：{sorted(set(REQUIRED_GATES) - set(gate_ids))}")
    sha = _db_sha256(shadow)
    vmeta = _vec_meta(shadow)
    manifest = {
        "build_id": f"refresh-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-{sha[:12]}",
        "schema_version": _schema_version(shadow),
        "question_set_hash": qhash,
        "vector_count": vec_count,
        "vec_model": vmeta.get("model"),
        "vec_dim": vmeta.get("dim"),
        "question_count": counts.get("questions"),
        "doc_content_count": counts.get("doc_contents"),
        "gate_verdict": "PASS",
        "gate_ids": gate_ids,
        "gate_states": {str(g.get("id")): g.get("state") for g in gates},
        "golden": _golden_summary(gates),
        "gate_inputs": _gate_input_identities(build_dir),
        "validated_at": datetime.now().isoformat(timespec="seconds"),
        "publish_status": "pending",
        "publishable": True,
        "db_sha256": sha,
        "db_size": shadow.stat().st_size,
        "shadow_name": shadow.name,
    }
    path = build_dir / PUBLISH_MANIFEST
    _atomic_write_json(path, manifest)
    # D-31 第二层：每次构建生成唯一历史文件，不覆盖；历史文件不参与 --swap-only 授权。
    _atomic_write_json(_publish_history_path(build_dir, manifest["build_id"]), manifest)
    return path


def _mark_publish_status(build_dir: Path, manifest_path: Path, status: str,
                         **extra) -> Path | None:
    """把当前授权与历史凭证一起改成终态；返回历史文件路径。

    published 同时把当前清单标成不可再次授权，防止旧影子库靠 --swap-only 重放。
    """
    try:
        m = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # 2026-12-22 复核 P2-3：同一 build_id 会被标多次（published → published_verify_failed），
    # 历史文件按 build_id 覆盖会丢掉前一个终态；把状态迁移追加进 status_history 留痕。
    prev_status = m.get("publish_status")
    if prev_status and prev_status != status:
        m.setdefault("status_history", []).append(
            {"status": prev_status, "at": datetime.now().isoformat(timespec="seconds")})
    m.update(extra)
    m["publish_status"] = status
    if status == "published":
        m["publishable"] = False
        m["published_at"] = datetime.now().isoformat(timespec="seconds")
        m["consumed_at"] = m["published_at"]
    elif status == "rolled_back":
        m["publishable"] = False
        m["rolled_back_at"] = datetime.now().isoformat(timespec="seconds")
    elif status == "rollback_failed":
        m["publishable"] = False
        m["rollback_failed_at"] = datetime.now().isoformat(timespec="seconds")
    elif status == "published_verify_failed":
        # 切换已完成但切换后实跑门禁 FAIL：凭证必须不可再授权（防 --swap-only 重放）
        m["publishable"] = False
        m["verify_failed_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(Path(manifest_path), m)
    build_id = str(m.get("build_id") or Path(manifest_path).stem)
    hist = _publish_history_path(build_dir, build_id)
    try:
        _atomic_write_json(hist, m)
    except OSError as ex:
        print(f"[warn] 发布历史 manifest 写入失败：{hist}（{ex}）", file=sys.stderr)
        return None
    return hist


def _verify_publish_manifest(build_dir: Path, shadow: Path) -> tuple[bool, str]:
    """--swap-only 的发布凭证校验：清单 + 数据库指纹必须同时匹配。"""
    path = build_dir / PUBLISH_MANIFEST
    if not path.exists():
        return False, f"缺少发布清单 {path.name}；先用普通 refresh 跑完门禁"
    try:
        m = json.loads(path.read_text(encoding="utf-8"))
    except Exception as ex:
        return False, f"发布清单不可读：{type(ex).__name__}: {ex}"
    if m.get("publishable") is not True or m.get("gate_verdict") != "PASS":
        return False, "发布清单未标记 PASS/publishable"
    if m.get("publish_status") != "pending" or m.get("consumed_at"):
        return False, "发布清单已被消费/非 pending，不能再授权 --swap-only"
    gate_ids = set(m.get("gate_ids") or [])
    missing = set(REQUIRED_GATES) - gate_ids
    if missing:
        return False, f"发布清单缺少门禁：{sorted(missing)}"
    if m.get("shadow_name") != shadow.name:
        return False, "发布清单对应的影子库名称不一致"
    # #54：非库输入（skip_log/retire_log/台账源库）变了，旧 PASS 的前提已不成立
    bound_inputs = m.get("gate_inputs")
    if bound_inputs is not None:
        current_inputs = _gate_input_identities(build_dir)
        for name, old in bound_inputs.items():
            if current_inputs.get(name) != old:
                return False, f"门禁输入 {name} 已变化，需重跑门禁后再发布"
    if m.get("db_sha256") != _db_sha256(shadow):
        return False, "影子库 sha256 与发布清单不一致（文件被替换或未跑完门禁）"
    if m.get("schema_version") != _schema_version(shadow):
        return False, "影子库 schema_version 与发布清单不一致"
    vec_count, qhash = _vec_state(shadow)
    if m.get("vector_count") != vec_count:
        return False, f"影子库向量数 {vec_count} 与清单 {m.get('vector_count')} 不一致"
    if m.get("question_set_hash") != qhash:
        return False, "影子库 question_set_hash 与清单不一致"
    counts = _counts(shadow)
    if m.get("question_count") != counts.get("questions"):
        return False, "影子库 questions 行数与清单不一致"
    if m.get("doc_content_count") != counts.get("doc_contents"):
        return False, "影子库 doc_contents 行数与清单不一致"
    return True, "发布清单校验通过"


def _restore(snapshot: Path, online: Path) -> str:
    """用快照原子覆盖线上库（快照本身保留，供人工回滚）。"""
    # 先把快照完整复制到同目录临时文件，再替换线上库，避免复制中断留下半个 db。
    # 旧线上库的 WAL/SHM 必须清干净；删不掉就不能声称已成功回滚。
    tmp = online.with_name(online.name + ".restore.tmp")
    try:
        shutil.copy2(snapshot, tmp)
        # Windows 上对只读句柄 fsync 会报 EBADF（Errno 9），必须用可写句柄。
        with tmp.open("rb+") as stream:
            os.fsync(stream.fileno())
        warns = _remove_sidecars(online)
        if warns:
            raise OSError("无法清理线上库侧车：" + "; ".join(warns))
        os.replace(tmp, online)
    finally:
        tmp.unlink(missing_ok=True)
    return f"已从快照 {snapshot.name} 回滚线上库"


def _rollback_swap(snapshot: Path | None, online: Path) -> str:
    """恢复切换前状态；首次发布前没有线上库时，删除本次异常发布的数据库。"""
    if snapshot is not None:
        return _restore(snapshot, online)
    warns = _remove_sidecars(online)
    if warns:
        raise OSError("无法清理异常发布库侧车：" + "; ".join(warns))
    online.unlink(missing_ok=True)
    if online.exists():
        raise OSError(f"无法移除异常发布库：{online}")
    return "切换前不存在线上库，已移除本次异常发布的数据库"


def build_shadow(shadow: Path) -> dict:
    from mianjing_kb.build_db import build
    return build(out_db=shadow)


def copy_vec(src_db: Path, dst_db: Path) -> dict:
    """把现行库 vec_questions 回填进影子库；返回结构化结果。

    返回 {ok, kind, detail?, vectors, src_vectors, questions}；kind ∈
    absent / copied / misaligned / null_hash / orphan_vectors / no_sqlite_vec / vec_short / error。
    """
    # 评审 M6：旧实现自己拼 `file:{path}?mode=rwc`——文件名里的 `?`/`#` 会被 SQLite 当成
    # 查询串/片段分隔符，连到另一个文件却照样"拷贝成功"。统一走 kbdb.rwc_uri 的百分号编码。
    con = sqlite3.connect(kbdb.rwc_uri(dst_db), uri=True)
    try:
        con.execute("ATTACH DATABASE ? AS cur", (_ro_uri(src_db),))
        try:
            import sqlite_vec
        except ImportError:
            return {"ok": False, "kind": "no_sqlite_vec", "detail": "sqlite_vec 不可用"}
        con.enable_load_extension(True)
        sqlite_vec.load(con)
        con.enable_load_extension(False)
        has = con.execute("SELECT COUNT(*) FROM cur.sqlite_master "
                          "WHERE type='table' AND name='vec_questions'").fetchone()[0]
        if not has:
            return {"ok": True, "kind": "absent", "detail": "现行库无向量表"}
        try:
            from mianjing_kb.embed_questions import create_vec_table, vec_metadata_ready
            if not vec_metadata_ready(con, "vec_questions", schema="cur"):
                return {"ok": False, "kind": "vec_schema_old",
                        "detail": "现行向量表没有 topic/qtype/difficulty/q_key 元数据列；"
                                  "请用 --reembed 重建"}
        except Exception as ex:  # noqa: BLE001
            return {"ok": False, "kind": "error",
                    "detail": f"向量表结构检查失败 {type(ex).__name__}: {str(ex)[:80]}"}
        n_q_dst = con.execute("SELECT COUNT(*) FROM main.questions").fetchone()[0]
        # ① 两侧 q_norm_hash 同为空时，下面的对齐校验会"全等于空"而误判通过
        both_empty = con.execute(
            "SELECT COUNT(*) FROM cur.questions c JOIN main.questions m ON m.qid=c.qid "
            "WHERE COALESCE(c.q_norm_hash,'')='' AND COALESCE(m.q_norm_hash,'')=''"
        ).fetchone()[0]
        if both_empty:
            return {"ok": False, "kind": "null_hash",
                    "detail": f"{both_empty} 行两侧 q_norm_hash 均为空，无法校验向量归属"}
        try:
            mis = con.execute(
                "SELECT COUNT(*) FROM cur.questions c LEFT JOIN main.questions m "
                "ON m.qid=c.qid "
                "WHERE m.qid IS NULL OR COALESCE(c.q_norm_hash,'')!=COALESCE(m.q_norm_hash,'')"
            ).fetchone()[0]
        except Exception as ex:  # noqa: BLE001
            return {"ok": False, "kind": "error",
                    "detail": f"向量对齐校验失败（questions 表/列缺失？）{type(ex).__name__}: {str(ex)[:80]}"}
        if mis:
            return {"ok": False, "kind": "misaligned",
                    "detail": f"现行库 {mis} 行 qid/q_norm_hash 与影子库不匹配——重切后请 --reembed"}
        # ② 现行库孤立的向量行（rowid 找不到题目）不能拷
        orphan = con.execute(
            "SELECT COUNT(*) FROM cur.vec_questions v LEFT JOIN cur.questions q ON q.qid=v.rowid "
            "WHERE q.qid IS NULL").fetchone()[0]
        if orphan:
            return {"ok": False, "kind": "orphan_vectors",
                    "detail": f"现行库有 {orphan} 条孤立向量（rowid 无对应题目）"}
        # T29：题集指纹必须一致，否则向量是旧的，切过去会静默错配。
        try:
            src_hash = con.execute(
                "SELECT value FROM cur.vec_meta WHERE key='question_set_hash'").fetchone()
        except Exception:  # noqa: BLE001
            src_hash = None
        if not src_hash or not src_hash[0]:
            return {"ok": False, "kind": "vec_meta_missing",
                    "detail": "现行向量表没有题集指纹（T29 前旧库）；请用 --reembed 重建"}
        from mianjing_kb.embed_questions import question_set_hash, write_vec_meta
        src_meta: dict[str, str] = {}
        try:  # 权重指纹随源向量一起拷贝；老库没有该键时记空串，不冒充当前环境权重
            src_meta = {str(r[0]): str(r[1]) for r in con.execute(
                "SELECT key,value FROM cur.vec_meta")}
        except Exception:  # noqa: BLE001
            pass
        dst_hash = question_set_hash(con)
        if src_hash[0] != dst_hash:
            return {"ok": False, "kind": "vec_set_mismatch",
                    "detail": f"向量题集指纹不一致 src={src_hash[0][:12]} dst={dst_hash[:12]}；"
                              "请用 --reembed 重建"}
        from mianjing_kb.embed_questions import create_vec_table
        create_vec_table(con)
        con.execute("INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                    "SELECT rowid, embedding, topic, qtype, difficulty, q_key "
                    "FROM cur.vec_questions")
        write_vec_meta(con, src_hash[0], model_sha256=src_meta.get("model_sha256", ""))
        n_dst = con.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0]
        n_src = con.execute("SELECT COUNT(*) FROM cur.vec_questions").fetchone()[0]
        con.commit()
        if n_dst != n_src:
            return {"ok": False, "kind": "error", "detail": f"向量回填行数不一致 {n_dst}!={n_src}"}
        if n_dst < n_q_dst:
            return {"ok": False, "kind": "vec_short",
                    "detail": f"向量 {n_dst} < 题目 {n_q_dst}——请用 --reembed 重建向量"}
        return {"ok": True, "kind": "copied", "vectors": n_dst,
                "src_vectors": n_src, "questions": n_q_dst}
    except Exception as ex:  # noqa: BLE001
        return {"ok": False, "kind": "error", "detail": f"{type(ex).__name__}: {str(ex)[:120]}"}
    finally:
        con.close()


def check_reembed(shadow: Path, emb: dict) -> str | None:
    """--reembed 后校验：向量数必须等于题目数，否则不许切换。"""
    q = _counts(shadow)
    n_vec, n_q = q.get("vec_questions"), q.get("questions")
    if emb.get("vectors") is None or n_vec is None:
        return "重嵌入未产出向量表"
    if n_vec != n_q:
        return f"重嵌入向量 {n_vec} != 题目 {n_q}"
    return None


def _g9_base() -> dict:
    """G9 门禁骨架（级别与 SQL 阈值单一来源，供 consistency_check 核对文档）。"""
    return {"id": "G9", "name": "Golden Query 检索质量", "level": "硬",
            "details": [], "detail": {}, "sql": f"Recall@5 >= {GOLDEN_MIN_RECALL}",
            "fails": []}


def g9_golden_queries(shadow: Path, baseline_path: Path | None = None,
                      accept_regression: str | None = None) -> dict:
    """D-34：全量 Golden Query 检索质量门禁（硬门；50 条金标已全量人工审核）。

    2026-12-15（评审 P0-1）：门禁口径与产品默认通道对齐——影子库有向量表就跑 hybrid，
    否则退 kw（旧实现恒跑 kw，量的不是用户实际用的那条路）。
    2026-12-19：50 条金标已完成人工复核，升级为硬门；stale/hidden/未全审一律 FAIL，
    Recall@5 低于 GOLDEN_MIN_RECALL 也 FAIL，不再按警告级放行。
    2026-12-19：在绝对兜底线之外补「相对上次发布」的逐条 paired 回归门
    （`golden_regress`）；有意改检索口径时用 `--accept-golden-regression "<原因>"` 显式放行并留痕。
    回归比较只在显式传入 `baseline_path` 时进行；此时另附内部字段 `_verify_view`（追加回归门
    之前的"无基线口径"快照，供 refresh 切换后按 sha256 复用写 verify_report，不带逐条明细）。
    不传 `baseline_path` 的实跑本身也不做回归比较、不带逐条明细。
    """
    path = REPO_ROOT / "eval" / "golden_queries.yaml"
    base = _g9_base()
    if not path.exists():
        return {**base, "state": "FAIL", "fails": [f"Golden Query 缺失：{path}"]}
    try:
        from mianjing_kb import eval_retrieval as ER
        queries = ER.load_queries(path)
        mode = "kw"
        try:   # 只读探表，不走 search._con（那会加载扩展，且对不存在的库会建空文件）
            import sqlite3 as _sq
            con = _sq.connect(f"file:{shadow}?mode=ro", uri=True)
            try:
                has_vec = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='vec_questions'").fetchone()
            finally:
                con.close()
            mode = "hybrid" if has_vec else "kw"
        except Exception:  # noqa: BLE001 —— 探不到就按 kw 口径，不让门禁因探表失败而 FAIL
            mode = "kw"
        res = ER.evaluate_golden(shadow, queries, k=10, mode=mode)
    except Exception as ex:  # noqa: BLE001 —— 门禁必须给出明确失败，不吞异常
        return {**base, "state": "FAIL", "fails": [f"{type(ex).__name__}: {ex}"]}
    recall = res.get("recall_at_5")
    reviewed = res.get("reviewed_count") or 0
    stale = res.get("stale_expectations") or []
    reanchored = res.get("reanchored_expectations") or []
    details = [f"recall@5={recall}", f"mode={mode}", f"reviewed={reviewed}/{res.get('queries')}",
               f"scored={res.get('scored_queries')}"]
    detail = {"recall_at_5": recall, "mode": mode, "reviewed": reviewed,
              "queries": res.get("queries"), "scored_queries": res.get("scored_queries")}
    if reanchored:
        # 完整键漂移不影响指标（recall 按 q_norm_hash 匹配），只写进 details 供人工复核，
        # 不改门禁状态——金标指向已退役文档是台账问题，不是检索质量问题。
        details.append(f"reanchored_expectations={len(reanchored)}")
        detail["reanchored_expectations"] = len(reanchored)
    if stale:
        details.append(f"stale_expectations={len(stale)}")
        detail["stale_expectations"] = len(stale)
        return {**base, "state": "FAIL", "details": details, "detail": detail,
                "fails": [f"{len(stale)} 个金标期望项已不在库内（归一器换版或定向重切），"
                          "指标口径已漂移，需重新锚定 expect_q_keys"]}
    hidden = res.get("hidden_expectations") or []
    if hidden:
        # 2026-12-18：行在库内但被检索可见性过滤隐藏（空答案 / rejected / toc_noise），
        # 检索永远拿不到、期望恒 0 分——硬门下与 stale 同等处理，不能当"跑通了"。
        details.append(f"hidden_expectations={len(hidden)}")
        detail["hidden_expectations"] = len(hidden)
        return {**base, "state": "FAIL", "details": details, "detail": detail,
                "fails": [f"{len(hidden)} 个金标期望项被检索可见性过滤隐藏（空答案/rejected），"
                          "检索拿不到，需人工复核后重锚 expect_q_keys"]}
    if reviewed < (res.get("queries") or 0):
        return {**base, "state": "FAIL", "details": details, "detail": detail,
                "fails": ["Golden Query 尚未全量人工审核，阻断发布"]}
    # 2026-12-20：无期望（域外弃答类）查询的弃答回归保护——6 条在 hybrid 下必须 insufficient=True。
    no_answer_n = res.get("no_answer_queries") or 0
    refusal_false = res.get("refusal_false_sufficient") or []
    refusal_summary = {
        "queries": no_answer_n,
        "checked": res.get("refusal_checked") or 0,
        "insufficient": res.get("refusal_insufficient") or 0,
        "false_sufficient": len(refusal_false),
        "relevance_floor": res.get("relevance_floor"),
    }
    if no_answer_n:
        detail["refusal"] = refusal_summary
        details.append(f"refusal={refusal_summary['insufficient']}/{no_answer_n} insufficient"
                       f"（checked={refusal_summary['checked']}，floor={res.get('relevance_floor')}）")
    if mode == "hybrid" and refusal_false:
        return {**base, "state": "FAIL", "details": details, "detail": detail,
                "fails": [f"弃答回归：{len(refusal_false)} 条无期望查询未判 insufficient"
                          f"（{', '.join(str(q) for q in refusal_false[:3])}）；"
                          "核查 relevance_floor 与向量通道，不应把域外问题当资料充分"]}
    if recall is None or recall < GOLDEN_MIN_RECALL:
        return {**base, "state": "FAIL", "details": details, "detail": detail,
                "fails": [f"Recall@5 {recall} < {GOLDEN_MIN_RECALL}"]}
    # 回归门：相对上次发布的逐条 paired 对比（不替代绝对兜底线）。
    # 只有显式传入 baseline_path 才比较：避免拿刚更新的基线和自己比，也避免把 50 条
    # per_query 明细写进 verify_report。
    # 2026-12-23（性能评审 P2-2）：进回归门前先留"无基线口径"快照——refresh 切换后若线上库
    # 与门禁时的影子库字节一致（sha256 相同），verify_report 直接复用它，不再重跑第二遍门禁；
    # 快照与"单独不传 baseline_path 实跑"同形（state=PASS，无 per_query/regression 字段）。
    verify_view: dict | None = None
    if baseline_path is not None:
        verify_view = {**base, "state": "PASS", "details": list(details), "detail": dict(detail)}
        reg = GR.check_regression(res, mode, Path(baseline_path),
                                  anchor_path=Path(baseline_path).with_name(GR.ANCHOR_BASELINE_NAME),
                                  golden_path=path)
        details += reg["details"]
        detail["regression"] = reg["summary"]
        detail["per_query"] = reg["per_query"]
        detail["refusal_snapshot"] = reg.get("refusal")
        if reg["summary"].get("refusal") is not None:
            detail["refusal"] = reg["summary"]["refusal"]
        if reg.get("golden_sha256"):
            detail["golden_sha256"] = reg["golden_sha256"]
        if reg["fails"]:
            reason = (accept_regression or "").strip()
            if not reason:
                fail = {**base, "state": "FAIL", "details": details, "detail": detail,
                        "fails": reg["fails"] + ["如为有意变更（换模型/调检索口径），人工复核后用 "
                                                 "--accept-golden-regression \"原因\" 放行"]}
                if verify_view is not None:
                    fail["_verify_view"] = verify_view
                return fail
            details.append(f"regression=accepted（人工放行：{reason}）")
            detail["regression_accepted"] = reason
        warns = reg.get("warns") or []
        if warns:
            # 告警级回归项（锚点不可比 / 无期望查询未做弃答判定）：回归门仍 PASS/放行，
            # 但对应保护已失效，按 WARN 写进 verify_report 并分项说明原因。
            if any("锚点" in str(w) for w in warns):
                details.append("regression=WARN（锚点基线失效：累计漂移保护未生效）")
            if any(("弃答" in str(w) or "未做弃答" in str(w)) for w in warns):
                details.append("regression=WARN（弃答判定未生效：域外查询回归保护不完整）")
            if not any("regression=WARN" in d for d in details):
                details.append("regression=WARN（回归告警）")
            detail["regression_warnings"] = warns
            warn_gate = {**base, "state": "WARN", "details": details, "detail": detail,
                         "fails": [], "warns": warns}
            if verify_view is not None:
                warn_gate["_verify_view"] = verify_view
            return warn_gate
    out_gate = {**base, "state": "PASS", "details": details, "detail": detail}
    if verify_view is not None:
        out_gate["_verify_view"] = verify_view
    return out_gate


def run_gates(shadow: Path, *, baseline_path: Path | None = None,
              accept_golden_regression: str | None = None) -> list[dict]:
    """G1-G5 + G8-G10 对影子库实跑（G6 打标、G7 文档一致性不在此跑）。

    `baseline_path` / `accept_golden_regression` 只透传给 G9 回归门；默认不做回归比较。
    """
    from mianjing_kb.verify_ledger import (g1_coverage, g2_chain, g3_topic, g4_index, g5_disk,
                               g8_single_identity, g10_answer_availability, load_skip_entries)
    kb_conn = sqlite3.connect(_ro_uri(Path(config.DB_PATH)), uri=True)
    kb_conn.row_factory = sqlite3.Row
    out_conn = sqlite3.connect(_ro_uri(shadow), uri=True)
    out_conn.row_factory = sqlite3.Row
    try:
        try:
            import sqlite_vec
            out_conn.enable_load_extension(True)
            sqlite_vec.load(out_conn)
            out_conn.enable_load_extension(False)
        except ImportError:
            pass
        skip_entries = load_skip_entries()
        skip = {rel: x["reason"] for rel, x in skip_entries.items()}
        gates = [
            g1_coverage(kb_conn, out_conn, skip, skip_entries),
            g2_chain(out_conn, Path(config.QUESTION_MD_DIR), Path(config.BUILD_DIR) / "ocr_text", skip),
            g3_topic(out_conn),
            g4_index(out_conn),
            g5_disk(kb_conn, Path(config.CORPUS_ROOT), Path(config.BUILD_DIR)),
            g8_single_identity(out_conn),
            g10_answer_availability(out_conn, kb_conn=kb_conn),
            g9_golden_queries(shadow, baseline_path=baseline_path,
                              accept_regression=accept_golden_regression),
        ]
        return gates
    finally:
        # 评审 T63：门禁函数抛异常时连接随 traceback 帧存活，Windows 下 refresh 的
        # _cleanup(shadow) 因句柄占用删不掉影子库，输出 leftover_locked 误导排查。
        kb_conn.close()
        out_conn.close()


def check_gates(gates: list[dict]) -> list[str]:
    """白名单校验：`REQUIRED_GATES`（G1-G5 + G8-G10）必须齐全；未知状态直接失败；硬门的 FAIL/SKIP 阻止切换。

    硬门 WARN 不阻止（与 G6b 小样本 WARN 同一口径：只提示，不替人拍板）；
    SKIP 说明关卡根本没跑，按失败处理，不能当成通过。
    """
    problems = []
    by_id = {g.get("id"): g for g in gates}
    for gid in REQUIRED_GATES:
        g = by_id.get(gid)
        if g is None:
            problems.append(f"{gid} 缺失")
            continue
        state = g.get("state")
        if state not in KNOWN_STATES:
            problems.append(f"{gid} 未知状态 {state!r}")
            continue
        if g.get("level") == "硬" and state in ("FAIL", "SKIP"):
            problems.append(f"{gid} 硬门 {state}")
    return problems


def _release_questions_map(path: Path) -> dict[str, str]:
    """读检索库 questions 的 {稳定键: a_text}；老库无 q_key 列时用 doc_hash:q_norm_hash 兜底。"""
    con = sqlite3.connect(_ro_uri(path), uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(questions)")}
        if not cols or "a_text" not in cols:
            return {}
        parts = []
        if "q_key" in cols:
            parts.append("NULLIF(q_key,'')")
        if "doc_hash" in cols and "q_norm_hash" in cols:
            parts.append("(COALESCE(doc_hash,'')||':'||COALESCE(q_norm_hash,''))")
        if not parts:
            return {}
        key_expr = parts[0] if len(parts) == 1 else f"COALESCE({', '.join(parts)})"
        rows = con.execute(f"SELECT {key_expr}, COALESCE(a_text,'') FROM questions").fetchall()
        return {r[0]: r[1] for r in rows if r[0]}
    finally:
        con.close()


def _kb_qtext_map(kb_path: Path) -> dict[str, str]:
    """主库 questions {稳定键: q_text}，用于识别“答案变短”是否只是去掉重复题干。"""
    if not kb_path.exists():
        return {}
    con = sqlite3.connect(_ro_uri(kb_path), uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(questions)")}
        if not {"q_key", "q_text", "doc_hash", "q_norm_hash"} <= cols:
            return {}
        rows = con.execute(
            "SELECT COALESCE(NULLIF(q_key,''), doc_hash||':'||q_norm_hash), q_text "
            "FROM questions"
        ).fetchall()
        return {r[0]: (r[1] or "") for r in rows if r[0]}
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def _is_stem_repair(old_a: str, new_a: str, q_text: str) -> bool:
    """旧答案重复题干、新答案去掉重复题干（或幽灵答案清空）时不算缩量回归。

    规则与 `repair_answer_stem` 共用 `quality_rules.answer_stem_repair`（单一实现）。
    """
    return qrules.is_answer_stem_repair(q_text, old_a, new_a)


def _kb_reason_map(kb_path: Path) -> dict[str, tuple[str | None, str | None]]:
    """主库 questions {稳定键: (answer_state, 源文档 status)}，供对账解释差异题为何不在新库。"""
    if not kb_path.exists():
        return {}
    con = sqlite3.connect(_ro_uri(kb_path), uri=True)
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "questions" not in tables:
            return {}
        qcols = {r[1] for r in con.execute("PRAGMA table_info(questions)")}
        if "q_key" not in qcols:
            return {}
        has_docs = "source_documents" in tables
        if has_docs:
            dcols = {r[1] for r in con.execute("PRAGMA table_info(source_documents)")}
            if {"doc_hash", "status"} <= dcols:
                rows = con.execute(
                    "SELECT COALESCE(NULLIF(q.q_key,''), q.doc_hash||':'||q.q_norm_hash), "
                    "q.answer_state, sd.status FROM questions q "
                    "LEFT JOIN source_documents sd ON sd.doc_hash=q.doc_hash").fetchall()
                return {r[0]: (r[1], r[2]) for r in rows if r[0]}
        rows = con.execute(
            "SELECT COALESCE(NULLIF(q_key,''), doc_hash||':'||q_norm_hash), answer_state "
            "FROM questions").fetchall()
        return {r[0]: (r[1], None) for r in rows if r[0]}
    finally:
        con.close()


def shrink_guard(online: Path, shadow: Path, kb_path: Path) -> dict:
    """发布缩量保护（2026-12-16 复核 P1）：新旧检索库对比题干集合、答案长度与行数降幅。

    - 题目数：`shadow < online` 降幅超 `SHRINK_MAX_DROP_RATIO` → FAIL；
    - 题干集合：按稳定键（q_key，老库退 doc_hash:q_norm_hash）算 removed/added；
    - 答案长度：共有题里 `a_text` 变空或 < 原长 `SHRINK_ANSWER_KEEP_RATIO` 的占比超
      `SHRINK_MAX_ANSWER_SHRINK_RATIO` → FAIL；
    - 自动对账：被丢旧题 + 主库有而新库没有的题，按（源文档 status / answer_state）分桶，
      例如 P12 退役后主库比新库多出的题应全部落在 `doc=superseded` 桶里。
    样本量 < `SHRINK_MIN_SAMPLE` 时只报细节不判失败（小库/夹具不做比例判断）。
    """
    from collections import Counter

    out: dict = {"ok": True, "details": [], "fails": [], "reconcile": {}}
    if not online.exists():
        out["details"].append("首次发布：线上库不存在，跳过缩量比较")
        return out
    old = _release_questions_map(online)
    new = _release_questions_map(shadow)
    old_keys, new_keys = set(old), set(new)
    removed = sorted(old_keys - new_keys)
    added = sorted(new_keys - old_keys)
    common = old_keys & new_keys
    drop_ratio = len(removed) / len(old) if old else 0.0
    out["details"] += [f"online_questions={len(old)}", f"shadow_questions={len(new)}",
                       f"removed={len(removed)}", f"added={len(added)}",
                       f"drop_ratio={drop_ratio:.4f}"]
    qmap = _kb_qtext_map(kb_path)
    repaired = {k for k in common if _is_stem_repair(old[k], new[k], qmap.get(k, ""))}
    shrunk = [k for k in common
              if k not in repaired and old[k].strip()
              and (not new[k].strip()
                   or len(new[k]) < len(old[k]) * SHRINK_ANSWER_KEEP_RATIO)]
    lost = [k for k in common
            if k not in repaired and old[k].strip() and not new[k].strip()]
    shrink_ratio = len(shrunk) / len(common) if common else 0.0
    out["details"] += [f"answer_shrunk={len(shrunk)}", f"answer_lost={len(lost)}",
                       f"answer_repaired={len(repaired)}",
                       f"answer_shrink_ratio={shrink_ratio:.4f}",
                       f"min_sample={SHRINK_MIN_SAMPLE}"]
    if len(old) >= SHRINK_MIN_SAMPLE and drop_ratio > SHRINK_MAX_DROP_RATIO:
        out["fails"].append(
            f"题目数缩水 {len(removed)}/{len(old)}（{drop_ratio:.2%}）"
            f"超过阈值 {SHRINK_MAX_DROP_RATIO:.0%}")
    if len(common) >= SHRINK_MIN_SAMPLE and shrink_ratio > SHRINK_MAX_ANSWER_SHRINK_RATIO:
        out["fails"].append(
            f"答案明显变短 {len(shrunk)}/{len(common)}（{shrink_ratio:.2%}）"
            f"超过阈值 {SHRINK_MAX_ANSWER_SHRINK_RATIO:.0%}")
    if len(common) >= SHRINK_MIN_SAMPLE and len(lost) > SHRINK_MAX_ANSWER_LOST:
        out["fails"].append(
            f"答案变空 {len(lost)}/{len(common)}（上限 {SHRINK_MAX_ANSWER_LOST} 条，"
            "已排除题干重复修复导致的清空）")

    kb_map = _kb_reason_map(kb_path)
    if removed or kb_map:
        rem_reasons = Counter()
        for k in removed:
            info = kb_map.get(k)
            if info is None:
                rem_reasons["not_in_kb"] += 1
                continue
            state, doc_status = info
            if doc_status and doc_status != "classified":
                rem_reasons[f"doc={doc_status}"] += 1
            else:
                rem_reasons[f"kb_only/{state or 'unknown'}"] += 1
        kb_minus_new = [k for k in kb_map if k not in new_keys]
        kb_reasons = Counter()
        for k in kb_minus_new:
            state, doc_status = kb_map[k]
            if doc_status and doc_status != "classified":
                kb_reasons[f"doc={doc_status}"] += 1
            else:
                kb_reasons[f"answer_state={state or 'unknown'}"] += 1
        out["reconcile"] = {
            "removed_from_online": {"total": len(removed), "by_reason": dict(rem_reasons)},
            "kb_minus_shadow": {"total": len(kb_minus_new), "by_reason": dict(kb_reasons)},
            "samples": {"removed": removed[:10], "answer_shrunk": shrunk[:10]},
        }
    out["ok"] = not out["fails"]
    return out


def _disk_guard(online: Path, build_dir: Path) -> str | None:
    """磁盘余量：重建影子 + 快照 ≈ 线上库两份，再留 100MB 余量。"""
    if not online.exists():
        return None
    need = online.stat().st_size * 2 + 100 * 1024 * 1024
    free = shutil.disk_usage(build_dir).free
    if free < need:
        return (f"磁盘余量不足：需要约 {need / 1024 / 1024:.0f} MB，"
                f"可用 {free / 1024 / 1024:.0f} MB")
    return None


def _mark_indexed(kb_path: Path) -> str | None:
    """切换成功后回写 document_products.indexed_at，供 kb status 判断"未入索引"。

    只标有产物且已抽过的行；0 题件也算处理完并已进检索库。
    """
    try:
        con = kbdb.connect(kb_path, create=False)
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        con.execute("UPDATE document_products SET indexed_at=? WHERE extracted_at IS NOT NULL",
                    (now,))
        con.commit()
        con.close()
        return None
    except Exception as ex:  # noqa: BLE001 —— 回写失败不影响已完成的切换
        return f"{type(ex).__name__}: {ex}"


def _gates_verify_view(gates: list[dict]) -> list[dict]:
    """门禁实跑结果 → verify_report 口径：去掉内部字段；G9 取无基线快照（不含 per_query/回归字段）。"""
    out: list[dict] = []
    for g in gates:
        view = g.get("_verify_view")
        src = view if view is not None else g
        out.append({k: v for k, v in src.items() if not str(k).startswith("_")})
    return out


def _stamp_verify_report(build_dir: Path, online: Path, *,
                         reuse: tuple[str, list[dict]] | None = None) -> dict:
    """F3：切换后按线上库实跑 G1-G5/G8/G10 并落 verify_report.json/.md。

    修的是"refresh 换完库却不换报告"：报告里的 db_identity 还绑在切换前的影子/旧库上，
    status 每跑一次都判 STALE（生产 425 MB 库 2026-11-19 那版报告绑 425,476,096 B，
    线上已 425,480,192 B，一直红着）。必须在 os.replace + _mark_indexed 之后写，
    顺序反了就等于给旧指纹盖章。生产 2 万题实测这套门禁 15s 量级，代价可接受。
    G9 已升级为硬门并带 detail/sql 字段，与其余门禁一起写入 verify_report。

    2026-12-23（性能评审 P2-2）：主路径 / `--swap-only` 在切换前刚对影子库实跑过同一套
    门禁。若线上库主文件 sha256 与切换时影子库一致（`os.replace` 原样搬运字节，
    `_mark_indexed` 只写 kb.sqlite 不动检索库），直接复用第一遍结果（G9 取无基线快照），
    不再对同一份字节重跑第二遍；sha 不一致（切换窗口内文件被改）则照旧实跑一遍。
    库指纹仍在本函数里于 `_mark_indexed` 之后取；代价是切换瞬间的磁盘变化不再被复查。
    """
    from mianjing_kb import verify_ledger as vl
    t0 = time.perf_counter()
    gates: list[dict] | None = None
    reused = False
    if reuse is not None:
        sha, first = reuse
        if sha and first and _db_sha256(online) == sha:
            gates = _gates_verify_view(first)
            reused = True
    if gates is None:
        gates = run_gates(online)
    identity = {"kb": vl._db_identity(Path(config.DB_PATH)),
                "out": vl._db_identity(online)}
    js, _md = vl.write_report(build_dir, gates, time.perf_counter() - t0, identity)
    vl.write_backfill_plan(build_dir, gates)
    hard = [g["id"] for g in gates if g.get("level") == "硬" and g.get("state") == "FAIL"]
    return {"verdict": "FAIL" if hard else "PASS", "hard_fail": hard,
            "gates": {g["id"]: g.get("state") for g in gates},
            "report": js.name, "elapsed_sec": round(time.perf_counter() - t0, 1),
            "reused_gates": reused}


def _log(build_dir: Path, summary: dict) -> None:
    try:
        with (build_dir / LOG_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                                 **summary}, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def log_traceback(build_dir: Path, exc: BaseException, context: str) -> None:
    """关键失败：完整栈落 build/logs/errors-YYYY-MM-DD.log，清理 30 天前旧日志。

    日志写入失败绝不能反过来中断刷新主流程（此处吞 OSError）。
    """
    try:
        logs = Path(build_dir) / ERROR_LOG_DIR
        logs.mkdir(parents=True, exist_ok=True)
        cutoff = datetime.now().timestamp() - ERROR_LOG_KEEP_DAYS * 86400
        for old in logs.glob("errors-*.log"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
        today = datetime.now().strftime("%Y-%m-%d")
        with (logs / f"errors-{today}.log").open("a", encoding="utf-8") as fh:
            fh.write(f"=== {datetime.now().isoformat(timespec='seconds')} {context} ===\n")
            fh.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            fh.write("\n")
    except OSError:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="检索库影子重建 + G1-G5/G8/G10 门禁 + 原子切换")
    ap.add_argument("--reembed", action="store_true",
                    help="强制重跑向量化（题集结构变更后使用）")
    ap.add_argument("--copy-vec", action="store_true",
                    help="强制拷现行向量；指纹/结构不匹配则中止（默认自动判断）")
    ap.add_argument("--swap-only", action="store_true",
                    help="跳过重建/门禁，只对已建好的影子库重试切换")
    ap.add_argument("--accept-golden-regression", default=None, metavar="REASON",
                    help="显式放行 G9 相对上次发布的回归门（原因至少 8 个字符，写入发布清单与日志；"
                         "--swap-only 复核时需重新传入）")
    args = ap.parse_args(argv)
    accept_reason = (args.accept_golden_regression or "").strip()
    if args.accept_golden_regression is not None and len(accept_reason) < ACCEPT_REASON_MIN_LEN:
        print(json.dumps({"verdict": "ABORT",
                          "why": f"--accept-golden-regression 的原因至少 {ACCEPT_REASON_MIN_LEN} 个字符，"
                                 "要写清为什么这次变差是可接受的"},
                         ensure_ascii=False, indent=1))
        return 2

    started = time.perf_counter()
    build_dir = Path(config.BUILD_DIR)
    build_dir.mkdir(parents=True, exist_ok=True)
    shadow = build_dir / SHADOW_NAME
    online = build_dir / ONLINE_NAME

    # T15：refresh 也是写库工具，与 intake / batch_label / doc_convert 共用同一把写锁，
    # 否则 refresh 重建影子库期间别人往线上库写字，切换后这些写入会凭空消失。
    # 同一个 kb advisory lock 同时挡住并发 refresh；进程被强杀时由 OS 自动释放，无残留锁。
    kb_lock = wlock.write_lock("kb", tool="refresh", build_dir=build_dir,
                               wait_sec=KB_LOCK_WAIT_SEC, target=config.DB_PATH)
    try:
        kb_lock.__enter__()
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex),
                          "note": "已有写库工具/refresh 在写 kb/线上库，refresh 不与之并行；稍后重试"},
                         ensure_ascii=False, indent=1))
        return 2

    # P1-3：refresh 同时持 kb 与 online 两把锁。online 覆盖 copy_vec + os.replace，
    # 防止手跑 build_db / embed 在"影子已建好、尚未 swap"的窗口里重写线上库。
    online_lock = wlock.write_lock("online", tool="refresh", build_dir=build_dir,
                                   wait_sec=KB_LOCK_WAIT_SEC, target=online)
    try:
        online_lock.__enter__()
    except wlock.LockHeld as ex:
        kb_lock.__exit__(None, None, None)
        print(json.dumps({"verdict": "ABORT", "why": str(ex),
                          "note": "线上 面经库.db 正被其他工具写；refresh 拒绝在窗口外切换"},
                         ensure_ascii=False, indent=1))
        return 2

    swapped = False
    published = False
    gates_final: list[dict] | None = None
    snapshot: Path | None = None
    summary: dict = {}
    vec: dict | str = "skip"
    manifest: Path | None = None
    baseline_path = build_dir / GR.DEFAULT_BASELINE_NAME
    try:
        if args.swap_only:
            if not shadow.exists():
                print(json.dumps({"verdict": "ABORT", "why": f"影子库不存在：{shadow}"},
                                 ensure_ascii=False, indent=1))
                return 2
            ok, why = _verify_publish_manifest(build_dir, shadow)
            if not ok:
                print(json.dumps({"verdict": "ABORT", "why": why,
                                  "note": "拒绝切换未经门禁/被替换的影子库"},
                                 ensure_ascii=False, indent=1))
                return 2
            manifest = build_dir / PUBLISH_MANIFEST
            # 2026-12-22 复核 P1-4：先 checkpoint 再删侧车——直接删 -wal 会把还没落回主文件
            # 的已提交帧一起丢掉（旧实现只删不 checkpoint）。
            shadow_why = _checkpoint_shadow(shadow)
            if shadow_why:
                print(json.dumps({"verdict": "ABORT",
                                  "why": f"影子库 WAL 无法落回主文件：{shadow_why}",
                                  "note": f"线上 {ONLINE_NAME} 未动；影子库保留在 {shadow.name}，"
                                          "修复后可用 --swap-only 重试"},
                                 ensure_ascii=False, indent=1))
                return 2
            stale = _remove_shadow_sidecars(shadow)
            if stale:
                print(json.dumps({"verdict": "ABORT",
                                  "why": "影子库侧车删不掉，拒绝在旧 WAL 上切换",
                                  "leftover_locked": stale}, ensure_ascii=False, indent=1))
                return 2
            # #76：清单只是自洽 JSON，不证明门禁真跑过——发布前对影子再实跑一遍硬门禁。
            # 伪造/陈旧的 PASS 清单在这里被真实判定拦下（G9 为硬门，与主路径同口径）。
            gates_now = run_gates(shadow, baseline_path=baseline_path,
                                  accept_golden_regression=accept_reason)
            gates_final = gates_now
            problems = check_gates(gates_now)
            shrink = shrink_guard(online, shadow, Path(config.DB_PATH)) if not problems else None
            if shrink and not shrink["ok"]:
                problems = [f"发布缩量保护：{f}" for f in shrink["fails"]]
            if problems:
                print(json.dumps({"verdict": "ABORT",
                                  "why": "swap-only 复核门禁未过：" + "；".join(problems),
                                  "note": "发布清单的 PASS 不被信任；重跑 refresh 重建并过门禁",
                                  "gate_problems": problems,
                                  "shrink_guard": shrink},
                                 ensure_ascii=False, indent=1))
                return 2
        else:
            notes = _cleanup(shadow)
            if notes:
                print(json.dumps({"verdict": "ABORT",
                                  "why": "上次残留的影子文件删不掉，拒绝在旧文件上继续",
                                  "leftover_locked": notes}, ensure_ascii=False, indent=1))
                return 2

        if args.swap_only:
            stats = None
        else:
            why = _disk_guard(online, build_dir)
            if why:
                print(json.dumps({"verdict": "ABORT", "why": why}, ensure_ascii=False, indent=1))
                return 2
            stats = build_shadow(shadow)
            if args.reembed:
                from mianjing_kb.embed_questions import run as embed_run
                # --reembed 强制全量重嵌（2026-12-23 性能评审 P1-1）
                emb = embed_run(out_db=shadow, reuse=False)
                err = check_reembed(shadow, emb)
                if err:
                    _cleanup(shadow)
                    print(json.dumps({"verdict": "ABORT", "why": f"重嵌入校验失败：{err}",
                                      "note": "线上 面经库.db 未动"}, ensure_ascii=False, indent=1))
                    return 1
                vec = {"kind": "reembed", "vectors": emb.get("vectors")}
            else:
                res = copy_vec(online, shadow) if online.exists() else {
                    "ok": True, "kind": "absent", "detail": "线上库不存在"}
                # T29：默认 auto——结构/指纹不匹配时自动 reembed；misaligned/orphan 等
                # 源数据问题仍中止，不能拿错位向量兜底。
                if (not args.copy_vec and not res.get("ok")
                        and res.get("kind") in ("vec_schema_old", "vec_meta_missing",
                                                "vec_set_mismatch")):
                    from mianjing_kb.embed_questions import run as embed_run
                    # 自动重嵌按题面复用线上旧向量，只编码题面真的变了的题（P1-1）
                    emb = embed_run(out_db=shadow, reuse_from=online)
                    err = check_reembed(shadow, emb)
                    if err:
                        _cleanup(shadow)
                        print(json.dumps({"verdict": "ABORT", "why": f"自动重嵌入校验失败：{err}",
                                          "note": "线上 面经库.db 未动"},
                                         ensure_ascii=False, indent=1))
                        return 1
                    vec = {"kind": "auto_reembed", "vectors": emb.get("vectors"),
                           "reason": res.get("kind")}
                elif not res.get("ok"):
                    _cleanup(shadow)
                    print(json.dumps({"verdict": "ABORT",
                                      "why": f"向量回填失败: {res.get('kind')}: {res.get('detail', '')}",
                                      "note": "线上 面经库.db 未动；可 --reembed 重跑向量化后重试"},
                                     ensure_ascii=False, indent=1))
                    return 1
                else:
                    vec = {k: v for k, v in res.items() if k != "ok"}

            gates = run_gates(shadow, baseline_path=baseline_path,
                              accept_golden_regression=accept_reason)
            gates_final = gates
            problems = check_gates(gates)
            shrink = shrink_guard(online, shadow, Path(config.DB_PATH)) if not problems else None
            if shrink and not shrink["ok"]:
                problems = [f"发布缩量保护：{f}" for f in shrink["fails"]]
            summary = {
                "verdict": "PASS" if not problems else "FAIL",
                "build": {k: stats[k] for k in ("documents", "questions", "doc_contents", "size_mb")},
                "vec": vec,
                "gates": {g["id"]: g["state"] for g in gates},
                "gate_problems": problems,
                "shrink_guard": shrink,
                "gate_fail_samples": {g["id"]: g["fails"][:5]
                                      for g in gates if g["state"] in ("FAIL", "SKIP")},
            }
            if problems:
                _cleanup(shadow)
                summary["note"] = "影子库已删除，线上 面经库.db 未动（门禁阻止力，docs/15 §2.1）"
                summary["elapsed_sec"] = round(time.perf_counter() - started, 1)
                _log(build_dir, summary)
                print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
                return 1
            # 门禁全 PASS 才写发布凭证；--swap-only 之后必须凭它才能切换。
            manifest = _write_publish_manifest(build_dir, shadow, gates)
            summary["publish_manifest"] = manifest.name

        # 切换前完整性：影子必须能过 quick_check
        qc_shadow = _quick_check(shadow)
        if qc_shadow != "ok":
            _cleanup(shadow)
            print(json.dumps({"verdict": "ABORT", "why": f"影子库 quick_check 失败：{qc_shadow}",
                              "note": "线上 面经库.db 未动"}, ensure_ascii=False, indent=1))
            return 1
        pre = _counts(shadow)

        # 2026-12-22 评审 P1-10：影子库自身也必须先 checkpoint + 清侧车（旧实现只有
        # --swap-only 路径做 `_remove_shadow_sidecars`，主路径只靠写清单时那次不检查返回值
        # 的 checkpoint）。侧车残留时 os.replace 只搬主文件 → 只在 WAL 里的内容静默丢失。
        # 放在清单 sha256 复核之前：checkpoint 若真把帧落回主文件，sha 会变，随后的复核
        # 会 fail-closed 拦下（宁可重跑 refresh，也不带着不完整的库上线）。
        shadow_why = _checkpoint_shadow(shadow)
        if shadow_why:
            print(json.dumps({"verdict": "ABORT",
                              "why": f"影子库 WAL 无法落回主文件：{shadow_why}",
                              "note": f"线上 {ONLINE_NAME} 未动；影子库保留在 {shadow.name}，"
                                      "修复后可用 --swap-only 重试"},
                             ensure_ascii=False, indent=1))
            return 1
        stale_shadow = _remove_shadow_sidecars(shadow)
        if stale_shadow:
            print(json.dumps({"verdict": "ABORT",
                              "why": "影子库侧车删不掉，拒绝在旧 WAL 上切换",
                              "leftover_locked": stale_shadow,
                              "note": f"线上 {ONLINE_NAME} 未动；影子库保留在 {shadow.name}，"
                                      "修复后可用 --swap-only 重试"},
                             ensure_ascii=False, indent=1))
            return 1

        # #75：清单校验/quick_check/counts 都按路径名多次打开影子——发布前最后一刻
        # 再核一次 sha256，manifest 校验之后被换件的影子不得上线。
        # 2026-12-23（性能评审 P2-2）：这个 sha 同时记作"门禁所依据的库指纹"，切换后
        # 线上库 sha 与之相同则 verify_report 复用第一遍门禁，不再重跑第二遍。
        shadow_sha = _db_sha256(shadow)
        if manifest:
            try:
                m_final = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError) as ex:
                print(json.dumps({"verdict": "ABORT",
                                  "why": f"发布清单不可读：{type(ex).__name__}",
                                  "note": "线上 面经库.db 未动"}, ensure_ascii=False, indent=1))
                return 1
            if m_final.get("db_sha256") != shadow_sha:
                print(json.dumps({"verdict": "ABORT",
                                  "why": "影子库在清单校验后被替换（发布前 sha256 复核不符）",
                                  "note": "线上 面经库.db 未动；重跑 refresh 重建影子"},
                                 ensure_ascii=False, indent=1))
                return 1

        try:
            snapshot = _snapshot(online)
        except Exception as ex:  # noqa: BLE001 —— 没有可信回滚点就不切换
            # M7：快照坏了却继续 os.replace，等于把"回滚点"变成一份半成品。
            print(json.dumps({"verdict": "ABORT",
                              "why": f"切换前快照失败：{type(ex).__name__}: {ex}",
                              "note": f"线上 {ONLINE_NAME} 未动；影子库保留在 {shadow.name}，"
                                      "修复后可用 --swap-only 重试"},
                             ensure_ascii=False, indent=1))
            return 1
        # 评审 H6：侧车必须在 os.replace 之前清掉。旧库的 -wal/-shm 一旦留到替换之后，就挂
        # 在新主文件旁边——此刻被 kill/断电，下一次打开会让 SQLite 拿旧 WAL 恢复新库，线上
        # 检索库静默损坏，而 quick_check/行数比对都在替换之后，救不回这个窗口。与 _restore
        # 同口径（先删侧车再 replace）；先 checkpoint 保证侧车里没有有效数据，切换失败时
        # 旧库不丢已提交帧。
        wal_why = _checkpoint_online(online)
        if wal_why:
            print(json.dumps({"verdict": "ABORT",
                              "why": f"旧线上库 WAL 无法落回主文件：{wal_why}",
                              "note": f"线上 {ONLINE_NAME} 未动；影子库保留在 {shadow.name}，"
                                      "修复后可用 --swap-only 重试"},
                             ensure_ascii=False, indent=1))
            return 1
        stale = _remove_sidecars(online)
        if stale:
            print(json.dumps({"verdict": "ABORT",
                              "why": "旧线上库侧车删不掉，拒绝在旧 WAL 上切换",
                              "leftover_locked": stale,
                              "note": f"线上 {ONLINE_NAME} 未动；影子库保留在 {shadow.name}，"
                                      "修复后可用 --swap-only 重试"},
                             ensure_ascii=False, indent=1))
            return 1
        try:
            os.replace(shadow, online)
        except OSError as ex:
            print(json.dumps({"verdict": "ABORT", "why": f"切换失败：{type(ex).__name__}: {ex}",
                              "note": f"影子库保留在 {shadow.name}，可用 --swap-only 重试；"
                                      "线上 面经库.db 未动"},
                             ensure_ascii=False, indent=1))
            return 1
        swapped = True

        # 侧车已在切换前清干净（清不掉就 ABORT），替换后不再删——此刻的侧车只可能属于新库。
        warns: list[str] = []
        post = _counts(online)
        qc_online = _quick_check(online)
        bad = []
        if qc_online != "ok":
            bad.append(f"线上 quick_check 失败：{qc_online}")
        if post != pre:
            bad.append(f"切换后行数不一致：{post} != {pre}")
        summary = summary or {"verdict": "PASS", "mode": "--swap-only"}
        summary.update({
            "vec": summary.get("vec", vec),
            "swapped": True,
            "post_check": {"quick_check": qc_online, "counts": post},
            "warnings": warns,
            "snapshot": snapshot.name if snapshot else None,
        })
        history = None
        if bad:
            rollback = _rollback_swap(snapshot, online)
            if manifest:
                _mark_publish_status(build_dir, manifest, "rolled_back",
                                     rollback=rollback, why=bad,
                                     snapshot=snapshot.name if snapshot else None)
            summary.update({"verdict": "ROLLED_BACK", "why": bad, "rollback": rollback})
            summary["elapsed_sec"] = round(time.perf_counter() - started, 1)
            _log(build_dir, summary)
            print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
            return 1
        if manifest:
            extra: dict = {"snapshot": snapshot.name if snapshot else None}
            if gates_final:
                # 最终一次实跑的门禁摘要（--swap-only 复核后的放行原因以此为准，不信任旧清单）
                extra["golden"] = _golden_summary(gates_final)
            history = _mark_publish_status(build_dir, manifest, "published", **extra)
            published = True
        summary["publish_status"] = "published"
        # 只有 G9 真的触发放行（detail.regression_accepted 存在）才记入日志摘要；
        # 传了开关但本次未回归时不写，避免把「带了参数」误读成「放行过」。
        g9_final = next((g for g in (gates_final or []) if g.get("id") == "G9"), {})
        accepted_reason = str((g9_final.get("detail") or {}).get("regression_accepted") or "").strip()
        if accepted_reason:
            summary["golden_regression_accepted"] = accepted_reason
        summary["publish_history"] = (str(history.relative_to(build_dir))
                                      if history else None)

        mark_warn = _mark_indexed(Path(config.DB_PATH))
        if mark_warn:
            warns.append(f"indexed_at 回写失败：{mark_warn}")
        # G9 回归基线：只在切换发布成功后重建（失败只告警，不影响已完成的切换）。
        # verify_report 不传 baseline_path、不做回归比较，不会拿新基线和自己比
        # （2026-12-23 起若线上库 sha 与门禁时影子一致，直接复用第一遍门禁的无基线快照）；
        # 仍放在报告前写，保证发布后的基线尽快落盘。
        if published:
            base_warn = _save_golden_baseline(
                build_dir, gates_final or [],
                note="refresh published" + (f"; accepted: {accepted_reason}" if accepted_reason else ""))
            if base_warn:
                warns.append(base_warn)
        # F3：报告必须晚于 _mark_indexed——回写会改 kb.sqlite 指纹，先写就又是 STALE。
        # 失败不回滚：切换本身已成功，报告写不出来只降级成"下次 status 仍提示跑 verify"。
        verify_failed: list[str] = []
        try:
            vr = _stamp_verify_report(
                build_dir, online,
                reuse=(shadow_sha, gates_final) if gates_final else None)
            summary["verify_report"] = vr
            if (vr or {}).get("verdict") == "FAIL":
                verify_failed = [str(x) for x in (vr.get("hard_fail") or [])] or ["未知硬门"]
        except Exception as ex:  # noqa: BLE001
            warns.append(f"verify_report 落盘失败：{type(ex).__name__}: {ex}")
        removed = _snapshot_gc(online)
        verdict = "PASS"
        rc = 0
        note = ("影子库已原子切换为线上 面经库.db"
                + (f"；旧库快照 {snapshot.name}（{ROLLBACK_DIR}/，回滚用）" if snapshot else ""))
        if verify_failed:
            # 2026-12-22 评审 P0-2：切换后实跑门禁 FAIL 不得再报 PASS + 退出码 0——
            # 自动化只看退出码，会把"线上库没过门禁"当成发布成功，而 verify_report.json
            # 里写着 FAIL。不回滚（切换已完成，回滚会丢掉已上线的新库），但必须非零退出
            # 并把清单终态改成 published_verify_failed，留痕可查。
            verdict = "VERIFY_FAIL"
            rc = 1
            note += (f"；切换后实跑门禁 FAIL：{'、'.join(verify_failed)}"
                     "（线上库未回滚，见 build/verify_report.json）")
            warns.append(f"切换后实跑门禁 FAIL：{verify_failed}")
            if manifest:
                _mark_publish_status(build_dir, manifest, "published_verify_failed",
                                     verify_report=summary.get("verify_report"))
            summary["publish_status"] = "published_verify_failed"
        summary.update({
            "verdict": verdict,
            "note": note,
            "snapshot_gc": removed,
            "elapsed_sec": round(time.perf_counter() - started, 1),
        })
        _log(build_dir, summary)
        print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
        return rc
    except Exception as ex:  # noqa: BLE001 —— 刷新失败必须保住线上库
        if swapped and not published:
            # 原子替换已经发生，但发布尚未完成（包括 counts/quick_check 自身抛异常）：
            # 必须恢复切换前状态，不能仅报告 ERROR_AFTER_SWAP 后把新库留在线上。
            try:
                rollback = _rollback_swap(snapshot, online)
                rollback_ok = True
            except Exception as rollback_ex:  # noqa: BLE001
                rollback = (f"回滚失败 {type(rollback_ex).__name__}: "
                            f"{str(rollback_ex)[:200]}")
                rollback_ok = False
            final_status = "rolled_back" if rollback_ok else "rollback_failed"
            if manifest:
                try:
                    _mark_publish_status(
                        build_dir, manifest, final_status,
                        rollback=rollback,
                        snapshot=snapshot.name if snapshot else None,
                        why=f"{type(ex).__name__}: {str(ex)[:200]}")
                except Exception as mark_ex:  # noqa: BLE001
                    rollback += (f"；发布清单状态写入失败 {type(mark_ex).__name__}: "
                                 f"{str(mark_ex)[:120]}")
            result = {
                "verdict": "ROLLED_BACK" if rollback_ok else "ROLLBACK_FAILED",
                "why": f"{type(ex).__name__}: {str(ex)[:200]}",
                "rollback": rollback,
                "snapshot": snapshot.name if snapshot else None,
                "note": ("切换后验证/发布阶段异常，已恢复切换前数据库"
                         if rollback_ok else "严重：切换后异常且自动回滚失败，必须人工恢复"),
                "elapsed_sec": round(time.perf_counter() - started, 1),
            }
            summary.update(result)
            _log(build_dir, summary)
            log_traceback(build_dir, ex, "refresh主流程（切换后异常/回滚）")
            print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
            return 1

        leftover = _cleanup(shadow) if not swapped else []
        keep = shadow.exists() and not swapped
        log_traceback(build_dir, ex, "refresh收尾")
        print(json.dumps({"verdict": "ABORT" if not swapped else "ERROR_AFTER_PUBLISH",
                          "why": f"{type(ex).__name__}: {str(ex)[:200]}",
                          "leftover_locked": leftover,
                          "shadow_kept": keep,
                          "note": ("线上 面经库.db 未动" if not swapped
                                   else "数据库已通过切换后验证并标记发布；后续收尾失败，请检查日志")},
                         ensure_ascii=False, indent=1))
        return 1
    finally:
        online_lock.__exit__(None, None, None)
        kb_lock.__exit__(None, None, None)


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
