# -*- coding: utf-8 -*-
"""P3-② embed_questions：bge-small-zh-v1.5 (fastembed ONNX) 对 questions 表编码 → 面经库.db 向量列。

- 模型：BAAI/bge-small-zh-v1.5（512 维，~100MB ONNX；首跑自动下载，默认走 hf-mirror 国内镜像）
- 编码对象：q_text（题干最能代表题目语义；答案噪声大不编码）
- 落库：vec_questions USING vec0(embedding float[512])，rowid=qid；DROP+CREATE 全量重建
用法：
    python -m mianjing_kb.embed_questions            # 全量编码（首次含模型下载）
    python -m mianjing_kb.embed_questions --check    # 只验证模型可用性
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb.kb import config, wlock  # noqa: E402

OUT_DB = Path(config.BUILD_DIR) / "面经库.db"
MODEL = "BAAI/bge-small-zh-v1.5"
DIM = 512
# 2026-12-23 性能评审 P0-1：旧实现按 qid 顺序每批 256 条交给 fastembed，而 fastembed 内部
# 按批内最长文本补齐（没有按长度重排）。只要批里混进一条 500 字题面，8 头 × 256 × 512²
# 的注意力张量就约 2.1 GB。改为按长度排序后小批编码，把极值对齐到同一批，避免长题拖累
# 一整批短题；batch 仍可显式传入（测试/特殊场景）。
BATCH = 32
EMBED_CHARS = 500
# T44 #61：模型也要有 artifact 身份。fastembed 的缓存只按模型名+`HF_ENDPOINT` 命中，
# 拿不到"这份权重是不是当初验过的那份"——缓存被换件/镜像回源变了都静默生效。
# 这两行钉住实测跑通的那份产物（HF revision + ONNX 文件 sha256），
# `--verify-model` 与集成回归都按它校验；换模型必须同时改这两行与 CI 缓存键。
MODEL_REVISION = "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59"
MODEL_ONNX_SHA256 = "1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38"
# T1/T22：可下推的过滤字段进 vec0 metadata；position/quality/tags 是多选/自由文本，
# 不能做等值 metadata，留在 questions/question_tags 侧做过采样后的 SQL 过滤。
VEC_META_COLUMNS = ("topic", "qtype", "difficulty", "q_key")
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")  # fastembed 走国内镜像

_MODEL = None

STAGING_STATES = ("READY", "CLEANUP", "ENCODING", "VERIFY", "COMMIT", "DONE")


def _staging_marker(staging: Path) -> Path:
    """旁路库的同名运行标记：.<db>.vec-staging-<run_id>.run.json。"""
    return staging.with_name(staging.name[:-3] + ".run.json")


def _process_start(pid: int) -> float | None:
    """进程创建时间；没有 psutil 时返回 None（调用方按保守策略处理）。"""
    try:
        import psutil
        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 —— psutil 缺失/进程已退出
        return None


def _pid_alive(pid: int) -> bool:
    """只探测进程是否存在；Windows 下绝不能用 os.kill(pid, 0)（会 TerminateProcess）。"""
    if pid <= 0:
        return False
    try:
        import psutil
        return bool(psutil.pid_exists(pid))
    except Exception:  # noqa: BLE001 —— psutil 不可用时走平台探测
        pass
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _marker_is_live(data: dict) -> bool:
    """标记对应的进程是否仍可能是同一任务。

    PID 会被重用：只要拿不到创建时间，就保守认为“可能仍活着”，宁可中止也不删。
    """
    try:
        pid = int(data.get("pid"))
    except (TypeError, ValueError):
        return False
    if not _pid_alive(pid):
        return False
    marker_start = data.get("process_start")
    current_start = _process_start(pid)
    if marker_start is None or current_start is None:
        return True
    try:
        return abs(float(marker_start) - current_start) < 1.0
    except (TypeError, ValueError):
        return True


def _write_staging_marker(staging: Path, run_id: str, state: str) -> None:
    if state not in STAGING_STATES:
        raise ValueError(f"未知 staging 状态：{state}")
    data = {
        "run_id": run_id,
        "pid": os.getpid(),
        "process_start": _process_start(os.getpid()),
        "db": str(staging),
        "state": state,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    marker = _staging_marker(staging)
    tmp = marker.with_name(f".{marker.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, marker)


def _mark_staging(staging: Path, state: str) -> None:
    marker = _staging_marker(staging)
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data["state"] = state
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    tmp = marker.with_name(f".{marker.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, marker)


def _cleanup_stale_staging(out_db: Path) -> None:
    """D-30：清掉历史崩溃残留；发现仍活着的任务就中止新任务，不能误删。

    标准入口持有 online 写锁，所以正常不会出现第二个活任务；这里再按运行标记
    校验 PID + 进程创建时间，防止 PID 重用或绕过标准入口。
    """
    parent = Path(out_db).parent
    prefix = f".{Path(out_db).name}.vec-staging-"
    for st in sorted(parent.glob(prefix + "*.db")):
        marker = _staging_marker(st)
        if marker.exists():
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError) as ex:
                raise RuntimeError(f"staging 标记不可读，拒绝猜删：{marker}") from ex
            if _marker_is_live(data):
                raise RuntimeError(
                    f"发现仍在运行的 embed staging 任务（pid={data.get('pid')}）：{st}")
        for p in (st, Path(str(st) + "-wal"), Path(str(st) + "-shm"), marker):
            try:
                p.unlink(missing_ok=True)
            except OSError as ex:
                raise RuntimeError(f"历史 staging 清理失败：{p}（{ex}）") from ex
    # 只有标记、没有主库的残留也清掉；活标记同样中止。
    for marker in sorted(parent.glob(prefix + "*.run.json")):
        st = marker.with_name(marker.name[:-len(".run.json")] + ".db")
        if st.exists():
            continue
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if _marker_is_live(data):
            raise RuntimeError(
                f"发现仍在运行的 embed 任务标记（pid={data.get('pid')}）：{marker}")
        try:
            marker.unlink(missing_ok=True)
        except OSError as ex:
            raise RuntimeError(f"历史 staging 标记清理失败：{marker}（{ex}）") from ex


def _discard_staging(staging: Path) -> None:
    """本次任务结束后的自清理；失败只告警，不掩盖主流程结果。"""
    for p in (staging, Path(str(staging) + "-wal"), Path(str(staging) + "-shm"),
              _staging_marker(staging)):
        try:
            p.unlink(missing_ok=True)
        except OSError as ex:
            print(f"[warn] staging 清理失败：{p}（{ex}）", file=sys.stderr, flush=True)


def vec_schema() -> str:
    """vec0 建表 DDL 的唯一来源（embed / refresh.copy_vec / 测试共用）。"""
    return (f"embedding float[{DIM}], "
            "topic text, qtype text, difficulty integer, q_key text")


def create_vec_table(con) -> None:
    con.execute(f"CREATE VIRTUAL TABLE vec_questions USING vec0({vec_schema()})")


def vec_columns(con, name: str = "vec_questions", schema: str = "main") -> set[str]:
    """vec0 的列名；name 不存在返回空集。schema 可为 cur/main（ATTACH 后校验源表）。"""
    try:
        return {r[0] for r in con.execute(
            "SELECT name FROM pragma_table_info(?, ?)", (name, schema))}
    except Exception:  # noqa: BLE001 —— 表不存在/扩展未加载
        return set()


def vec_metadata_ready(con, name: str = "vec_questions", schema: str = "main") -> bool:
    return set(VEC_META_COLUMNS) <= vec_columns(con, name, schema)


def question_set_hash(con) -> str:
    """题集指纹：按稳定键排序后 sha256。copy_vec 用它拒绝"向量旧、题集新"的错配。

    2026-12-15：指纹从"只含身份键"扩到"身份键 + 题面"。向量是对 `q_text` 算的，
    只按 q_key 记指纹时，题面被改写（例如 build_db 新增的部首归一）指纹不变，
    refresh 会把旧向量原样拷进新库——向量与文本静默错配。带上题面后，
    任何题面变化都会让 copy_vec 失配并自动 reembed。

    极简/遗留库（questions 没有 q_text 列）退回只算身份键——那种库本来就没有可嵌入文本。
    退回条件必须**窄**：只有"缺 q_text 列"这一种情况可以降级，其它 SQL 错误一律抛出去。
    兜底过宽会让真实故障静默降级成弱指纹，正好放行"向量旧、题面新"的错配。
    """
    import hashlib
    import sqlite3
    try:
        rows = [f"{r[0] or ''}\x1f{r[1] or ''}" for r in con.execute(
            "SELECT COALESCE(NULLIF(q_key,''), doc_hash || ':' || q_norm_hash) AS k, q_text "
            "FROM questions ORDER BY k")]
    except sqlite3.OperationalError as ex:
        if "q_text" not in str(ex):   # 缺列以外的错误不吞
            raise
        rows = [str(r[0] or "") for r in con.execute(
            "SELECT COALESCE(NULLIF(q_key,''), doc_hash || ':' || q_norm_hash) AS k "
            "FROM questions ORDER BY k")]
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()


def current_model_sha256() -> str:
    """当前缓存 ONNX 权重的实际 sha256；拿不到（未下载/不可读）返回空串。

    与 `MODEL_ONNX_SHA256` 不同：这是"实际加载的那份权重"的指纹，供 vec_meta 记录与
    增量复用比对（2026-12-23 性能评审 P1-1）。
    """
    try:
        res = verify_model_artifact()
    except OSError:
        return ""
    return str(res.get("sha256") or "")


def write_vec_meta(con, qhash: str | None = None, model_sha256: str | None = None) -> None:
    """记录向量表身份：模型 / 维数 / 权重 sha256 / 题集指纹 / 构建时间（普通表，不属于 vec0）。

    `model_sha256=None` 时取当前缓存权重的实际 sha256（拿不到记空串，不会冒充已知身份）；
    拷贝向量（refresh.copy_vec）应显式传入源库 vec_meta 里的值，不能重写成当前环境的值。
    """
    from datetime import datetime
    if model_sha256 is None:
        model_sha256 = current_model_sha256()
    con.execute("CREATE TABLE IF NOT EXISTS vec_meta("
                " key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    vals = {"model": MODEL, "dim": str(DIM),
            "model_sha256": model_sha256 or "",
            "question_set_hash": qhash or question_set_hash(con),
            "built_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}
    con.executemany("INSERT INTO vec_meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", list(vals.items()))


def read_vec_meta(con) -> dict[str, str]:
    try:
        return {r[0]: r[1] for r in con.execute("SELECT key,value FROM vec_meta")}
    except Exception:  # noqa: BLE001
        return {}


def load_reusable(src, expect_model_sha256: str) -> dict[str, bytes]:
    """从已有向量表读出可复用向量：{q_text[:EMBED_CHARS]: embedding blob}。

    2026-12-23 性能评审 P1-1：refresh 旧逻辑只要题集指纹变一条题就全量重嵌。按题面复用
    线上向量可把重嵌范围缩到真正变化的题。模型名、维数、权重 sha256 任一缺失或不一致
    都返回空（退回全量重嵌）——宁可贵一点，也不能让不同权重空间的向量混进新表。
    """
    if not expect_model_sha256:
        return {}
    meta = read_vec_meta(src)
    if (meta.get("model"), meta.get("dim")) != (MODEL, str(DIM)):
        return {}
    if meta.get("model_sha256") != expect_model_sha256:
        return {}
    try:
        rows = src.execute(
            "SELECT q.q_text, v.embedding FROM vec_questions v "
            "JOIN questions q ON q.qid=v.rowid")
        out: dict[str, bytes] = {}
        for text, emb in rows:
            if isinstance(emb, memoryview):
                emb = bytes(emb)
            if not isinstance(emb, (bytes, bytearray)) or len(emb) != DIM * 4:
                continue
            out[(text or "")[:EMBED_CHARS]] = bytes(emb)
        return out
    except Exception:  # noqa: BLE001 —— 源库无向量表/结构不符都按不可复用处理
        return {}


def model_cache_dir() -> Path:
    """fastembed 的模型缓存根（与 CI 的 `FASTEMBED_CACHE_PATH` 同一个约定）。"""
    env = os.environ.get("FASTEMBED_CACHE_PATH")
    if env:
        return Path(env)
    root = os.environ.get("FASTEMBED_CACHE_DIR") or os.environ.get("FASTEMBED_CACHE_PATH")
    if root:
        return Path(root)
    return Path(os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp") / "fastembed_cache"


def _onnx_candidates(cache: Path) -> list[Path]:
    # fastembed 的缓存目录名用**发布方**（`models--Qdrant--bge-small-zh-v1.5`），
    # 而 MODEL 写的是 HF 上的 `BAAI/bge-small-zh-v1.5`：两者 org 不同，按名字段匹配。
    name = MODEL.partition("/")[2]
    if not name or not cache.exists():
        return []
    out: list[Path] = []
    for base in cache.glob(f"models--*--{name}"):
        out.extend(sorted(base.rglob("*.onnx")))
    return out


def verify_model_artifact(cache: Path | None = None) -> dict:
    """校验缓存里的 ONNX 权重是不是钉住的那份（T44 #61）。

    - 缓存不存在 / 没有 onnx → `ok=False`（还没下载，调用方决定是"先下载"还是"失败"）；
    - 哈希对不上 → `ok=False` + `mismatch`，调用方必须拒跑：说明缓存被换件或镜像回了别的权重，
      这时算出的向量和库里现存向量不在一个空间，KNN 结果会静默错。
    - 每次调用只读文件算哈希（~100MB，秒级），不做缓存。
    """
    import hashlib
    cache = Path(cache) if cache else model_cache_dir()
    files = _onnx_candidates(cache)
    if not files:
        return {"ok": False, "cache": str(cache), "reason": "缓存里没有 onnx（模型尚未下载）"}
    target = files[0]
    h = hashlib.sha256()
    with target.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    ok = digest == MODEL_ONNX_SHA256
    return {"ok": ok, "cache": str(cache), "file": str(target), "sha256": digest,
            "expected": MODEL_ONNX_SHA256, "revision": MODEL_REVISION,
            "reason": "" if ok else "ONNX 权重与钉住的 sha256 不一致（缓存被换件/镜像变更）"}


def get_model():
    global _MODEL
    if _MODEL is None:
        from fastembed import TextEmbedding
        _MODEL = TextEmbedding(MODEL)
    return _MODEL


def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    model = get_model()
    vecs = [list(v) for v in model.embed(texts)]
    if any(len(v) != DIM for v in vecs):
        raise ValueError(f"向量维度必须为 {DIM}，实际 {[len(v) for v in vecs]}")
    return vecs


def _open_ro_vec_db(path: Path):
    """只读打开带 sqlite_vec 的连接（复用源库读取用）。"""
    import sqlite3
    import sqlite_vec
    from mianjing_kb.kb import db as kbdb
    con = sqlite3.connect(kbdb.ro_uri(Path(path)), uri=True)
    con.enable_load_extension(True)
    try:
        sqlite_vec.load(con)
    finally:
        con.enable_load_extension(False)
    return con


def run(out_db: Path = OUT_DB, batch: int = BATCH, *, reuse: bool = True,
        reuse_from: Path | None = None) -> dict:
    """重建向量：先在旁路库编码并校验，再事务内替换线上 vec_questions。

    顺序很关键：模型加载 → 旁路编码 → 数量/题集指纹校验 → 事务切换 → 写 vec_meta。
    任何编码/模型失败都发生在替换之前，线上旧向量表保持可用。

    D-30：只保留本次 run_id 的 staging；启动时先清历史残留，清理失败直接中止。
    P1-1（2026-12-23）：默认按题面复用旧向量（`reuse_from` 缺省为 out_db 自身，refresh
    自动重嵌时传线上库）；`reuse=False`（refresh --reembed）强制全量重嵌。
    """
    import sqlite3
    import sqlite_vec
    out_db = Path(out_db)
    batch = max(1, int(batch))
    _cleanup_stale_staging(out_db)
    run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    staging = out_db.with_name(f".{out_db.name}.vec-staging-{run_id}.db")
    _write_staging_marker(staging, run_id, "READY")
    _mark_staging(staging, "CLEANUP")
    con = sqlite3.connect(str(out_db))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    total = con.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    qhash = question_set_hash(con)
    started = time.perf_counter()

    # 先初始化模型，绝不能先 DROP 旧表；模型下载/ONNX 初始化失败时旧索引仍在。
    try:
        model = get_model()
    except Exception:
        con.close()
        _discard_staging(staging)
        raise
    # 权重指纹与是否复用无关：reuse=False（--reembed）也要把本次编码用的真实权重记进
    # vec_meta，否则 meta.model_sha256 被写成空串，下一次自动重嵌会因指纹不一致再全量一遍。
    model_sha = current_model_sha256()

    old: dict[str, bytes] = {}
    if reuse and model_sha:
        src_path = Path(reuse_from) if reuse_from is not None else out_db
        reuse_con = None
        try:
            if src_path.exists():
                if src_path.resolve() == out_db.resolve():
                    old = load_reusable(con, model_sha)
                else:
                    reuse_con = _open_ro_vec_db(src_path)
                    old = load_reusable(reuse_con, model_sha)
        except Exception:  # noqa: BLE001 —— 源库不可读/无向量表都退回全量重嵌
            old = {}
        finally:
            if reuse_con is not None:
                reuse_con.close()

    try:
        st = sqlite3.connect(str(staging))
        st.enable_load_extension(True)
        sqlite_vec.load(st)
        st.enable_load_extension(False)
    except Exception:
        con.close()
        _discard_staging(staging)
        raise
    _mark_staging(staging, "ENCODING")
    insert_sql = ("INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                  "VALUES (?, ?, ?, ?, ?, ?)")
    try:
        st.execute(f"CREATE VIRTUAL TABLE vec_questions USING vec0({vec_schema()})")
        done = 0
        reused = 0
        embedded = 0
        pending: list = []
        reused_buf: list = []

        def flush_reused() -> None:
            nonlocal done
            if reused_buf:
                st.executemany(insert_sql, reused_buf)
                done += len(reused_buf)
                reused_buf.clear()

        def embed_pending() -> None:
            nonlocal done, embedded
            if not pending:
                return
            # 按长度排序后的小批：批内最长文本决定 padding，避免一条长题把整批短题拖到 512 token。
            vecs = model.embed([(r[1] or "")[:EMBED_CHARS] for r in pending])
            st.executemany(
                insert_sql,
                [(r[0], sqlite_vec.serialize_float32(list(v)),
                  r[2] or "", r[3] or "", r[4] if r[4] is not None else -1,
                  r[5] or "") for r, v in zip(pending, vecs)])
            done += len(pending)
            embedded += len(pending)
            pending.clear()
            print(f"[embed] {done}/{total} (reused={reused}, embedded={embedded})",
                  file=sys.stderr, flush=True)

        # P0-1：按题干长度排序（qid 做稳定次序），长题聚在一起，短题批不被长题拖累 padding。
        cur = con.execute(
            "SELECT qid, q_text, topic, qtype, difficulty, q_key FROM questions "
            "ORDER BY length(q_text), qid")
        for r in cur:
            blob = old.get((r[1] or "")[:EMBED_CHARS])
            if blob is not None:
                reused_buf.append((r[0], blob, r[2] or "", r[3] or "",
                                   r[4] if r[4] is not None else -1, r[5] or ""))
                reused += 1
                if len(reused_buf) >= 500:
                    flush_reused()
                continue
            pending.append(r)
            if len(pending) >= batch:
                embed_pending()
        cur.close()
        flush_reused()
        embed_pending()
        if done != total:
            raise RuntimeError(f"旁路写入行数不一致：{done} != {total}")
        st.commit()
        _mark_staging(staging, "VERIFY")
        built = st.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0]
        if built != total:
            raise RuntimeError(f"旁路向量数不一致：{built} != {total}")
        if question_set_hash(con) != qhash:
            raise RuntimeError("编码期间 questions 题集发生变化，拒绝切换向量表")

        con.execute("ATTACH DATABASE ? AS staging", (str(staging),))
        _mark_staging(staging, "COMMIT")
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DROP TABLE IF EXISTS main.vec_questions")
            create_vec_table(con)
            con.execute(
                "INSERT INTO main.vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                "SELECT rowid, embedding, topic, qtype, difficulty, q_key FROM staging.vec_questions")
            write_vec_meta(con, qhash, model_sha256=model_sha)
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.execute("DETACH DATABASE staging")
        _mark_staging(staging, "DONE")
    except Exception:
        # 模型/编码/切换任何一步失败都关闭主连接；旧 vec_questions 未被 DROP。
        con.close()
        raise
    finally:
        st.close()
        _discard_staging(staging)

    n = con.execute("SELECT COUNT(*) FROM vec_questions").fetchone()[0]
    elapsed = round(time.perf_counter() - started, 1)
    con.close()
    return {"model": MODEL, "dim": DIM, "vectors": n, "questions": total,
            "reused": reused, "embedded": embedded,
            "model_sha256": model_sha,
            "question_set_hash": qhash,
            "elapsed_sec": elapsed, "db": str(out_db)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="questions 向量化")
    ap.add_argument("--check", action="store_true", help="只验证模型加载")
    ap.add_argument("--verify-model", action="store_true",
                    help="校验缓存 ONNX 权重是否等于钉住的 sha256（T44 #61）；不一致非 0 退出")
    args = ap.parse_args(argv)
    if args.verify_model:
        res = verify_model_artifact()
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res["ok"] else 3
    if args.check:
        get_model()
        print(json.dumps({"ok": True, "model": MODEL}, ensure_ascii=False))
        return 0
    online = Path(config.BUILD_DIR) / "面经库.db"
    try:
        with wlock.write_lock("online", tool="embed", build_dir=online.parent, target=online):
            print(json.dumps(run(), ensure_ascii=False, indent=1))
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex),
                          "note": "另有工具在写线上库（refresh/build_db/embed）；稍后重试"},
                         ensure_ascii=False, indent=1))
        return 2
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
