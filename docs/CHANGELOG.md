# 工程变更日志（CHANGELOG）

> 状态：现行 · 最后更新：2026-12-24 · 适用版本：v2-R3
>
> 只记**工程变更**（代码、门禁、依赖、文档结构），不记数据快照——题数、库大小会随重建漂移，
> 一律以 `docs/29-数据基线与统计口径-2026-11-19.md` 为准。历史里程碑按日期倒序。
> 2026-11-16 之前的记录见 `docs/archive/` 与 git 历史，本表从外部 review 落地开始。

## 2026-12-24（review：标注表同行多题支持 + agree 形态口径 + 健壮性）

- **同行多题都能带答案（`scripts/gold_sheets.py`）**：原解析器单槽收尾，同一行两题都标 `Q@1 Q@23` 时第二题会误报“缺 E 或应标 QN”，表达不了真实语料里的一行多问（holdout v2 窗口内有 17 行含 ≥2 个问号，如 `b22f6e…` 第 7 行连续多问）→ 改为同一行可同时未收尾：`E` 默认收最早未收尾的那题（答案按阅读顺序结束），新增 `E@列号` 指定给哪题收尾；换行后的新题开始前，上一行起未收尾的 `Q` 仍报“缺 E 或应标 QN”（防漏 E 静默错绑）。`@N` 统一为题干在该行正文的 1-based 列，HELP 与 `docs/40` 同步说明。
- **`agree` 口径**：输出对比篇数；`doc_shape` 两边填得不同计 `形态不一致 N 篇` 并判不通过（`doc_shape` 是 gold 文档级字段）。
- **健壮性**：`--before/--after` 为负直接退出 2；只读库打不开时给 `[error]` 退出 2（不再 traceback）。
- **真实语料刷新**：按新 HELP 重生成 `build/gold/a` 25 张（刷新前确认 25 张均未被改动；仍为 6,058 行 / 窗口 3,523 行，round-trip 0 错）。
- **测试**：`tests/test_gold_sheets.py` 新增 2 项（同行多题 FIFO / `E@列号` / 列号对不上报错；同行多题漏 E 仍拦截），并扩 `agree` 形态不一致与参数校验断言。
- **文档一致性核对**：`docs/68` §2.2 外发审阅六文件行数表（注释称与 `tests/test_external_review.py` 钉值一致）此前停在旧值 261/701/207；改为 2026-12-24 实测现值 `privacy_scan` 269 / `llm_client` 833 / `wlock` 337（合计 2,247 行），§8.7 外发快照的 1,714 行保留并注明不回填；`docs/33` 补 `chunk_holdout.py` 的 `--window-lines` 与 `chunk_gold.py` 拒绝 `partial=true` 的说明；`eval/datasets/manifest.json` 8 项哈希/大小与实物逐一复核一致。

## 2026-12-24（切题金标标注表 `scripts/gold_sheets.py` + holdout v2 200 行窗口）

- **holdout v2 清单**：`kb chunk-holdout --out eval/chunk_gold/holdout_seed_v2.json --window-lines 200` 在真实语料生成 25 篇候选（短文档整篇、长文档 200 行哈希确定性窗口；窗口行合计 3,523，连同前后文共生成 6,058 行标注表），并在 `eval/datasets/manifest.json` 登记冻结（`chunk_holdout_candidates_v2`、`sha256=5e49bac0…`、22,988 B、`immutable=true`）。因候选池自 12-17 后变化，同种子重抽与 v1 仅 7 篇重合（v1 尚未标注，文件保留冻结不覆盖）。
- **标注表脚本 `scripts/gold_sheets.py`**：`make` 每篇生成一张 UTF-8-BOM 可填 txt（表头 `doc`/`text_sha256`/`shape`/`done`，窗口起止标记，不含任何切题预测；已有表不覆盖；表含原文，仓库内只允许写 `build/`，仓库外不拦；`make` 回显新建/跳过张数）；`build` 校验表头与指纹、`shape`、`done=yes`、行文本与行号、窗口覆盖、`Q` 收尾、同线多题列号、列号 ≥ 1，一次列出全部错误且不产出，缺一篇未 `done` 拒绝，产物 `schema=2`、`annotation_kind=gold`、`coordinate`/`boundary`、`manifest`/`manifest_sha256` 留痕（空文本零题样本不产表，按 `window=null`、`empty_text=true` 收入，`doc_shape=未知`）；`agree` 比对两份标注（拒绝同一目录），输出起点一致性 F1 与答案终点一致率（默认合格线 0.95/0.90，仍为建议值）；清单读取失败/非法 JSON 给清晰报错并退出 2。
- **评分器补口**：`chunk_gold.score_gold` 拒绝 `partial=true` 的试算集（`gold_sheets build --partial` 仍有未完成文档，不得进入验收评分）。
- **跨平台冻结哈希修复**：`kb chunk-holdout` 写清单/工作纸改 `newline="\n"`（Windows 原先默认写 CRLF，工作区字节与 CI 的 LF 检出不同，`eval/datasets/manifest.json` 的 sha256/size 在 CI 对不上——本次推送后 CI 实测暴露，已修）；`tests/test_chunk_holdout.py` 增一行 `b"\r" not in` 断言。
- **隐私门禁收口**：`privacy_scan` 对 JSON 里的哈希字段值（`doc_hash`/`md_sha256`/`text_sha256`/`sha256`/`dataset_sha256`/`q_key`/`q_norm_hash`）与 16+ 位十六进制对象键不再套 `cn_mobile`（`holdout_seed_v2.json` 的 doc_hash 含 11 位连续数字，实测误报 2 行）；正文/普通 JSON 字段里的裸十六进制照旧命中。测试：`tests/test_privacy_scan.py` +1；`privacy_scan` 属外发只读审阅单元，`tests/test_external_review.py` 行数钉值 261 → 269，**该单元需重跑一次外发审阅**。
- **真实语料验证**：`build/gold/a` 生成 25 张标注表并逐张 round-trip（填 `shape` + `done=yes` 后 `parse` 通过、0 题）；未标完时 `build` 拒绝且不产出 `--out`。测试：新增 `tests/test_gold_sheets.py` 7 项（make 不覆盖、build→`score_gold` 闭环、漏 E/改正文/删行/窗口外报错、未标完拒绝与 `partial` 不可评分、空文本零题样本、`agree` 一致/分歧/同目录、仓库非 `build/` 拒写），`tests/test_chunk_gold.py` +1（`partial` 拒绝）。
- **文档**：`docs/40` 补 holdout v2 与标注表脚本四步流程；`docs/33` 模块表补 `scripts/gold_sheets.py`、测试地图补 `test_gold_sheets.py`。

## 2026-12-23（性能/资源评审复核：P0-1 嵌入分批、P0-2 向量过采样、P1-1 向量增量复用）

- **P0-1 降低嵌入内存峰值**：`embed_questions.BATCH` 256→32，`run()` 改为 `ORDER BY length(q_text), qid` 后分批（原按 qid 顺序，fastembed 内部按批内最长文本 padding，一条 500 字题面会把整批拖到 512 token）；新增 `EMBED_CHARS=500` 统一截断口径。测试：`tests/test_embed_questions.py` +1。
- **P0-2 默认可见性过滤改 ×1.25 过采样**：新增 `VEC_OVERSAMPLE_VISIBLE=1.25` 与 `_oversample_plan(..., multiplier)`；仅默认可见性过滤时 k0=limit×1.25 起步，tags/position/quality 或旧表无 metadata 仍 ×4；**补采上限仍按 ×4 口径计算**，不足时翻倍可到旧实现的同一上限。测试：`tests/test_search.py` +3；生产只读实测 k=375 vs k=1200 前 300 条 qid 一致（138.8 ms→86.6 ms）。
- **P1-1 向量增量复用**：`embed_questions.run(..., reuse=True, reuse_from=None)` 按 `q_text[:500]` 复用旧向量；`vec_meta` 新增 `model_sha256`（实际 ONNX 权重 sha256），model/dim/sha 任一缺失或不一致退回全量；`refresh` 自动重嵌传 `reuse_from=线上库`、`--reembed` 传 `reuse=False`；`copy_vec` 透传源 `model_sha256`。老库无 `model_sha256` 时首次仍全量一次。测试：`tests/test_embed_questions.py` +3、`tests/test_refresh.py` +2。
- **复核补丁：`--reembed` 不再把 `vec_meta.model_sha256` 写空**：`embed_questions.run` 原按 `reuse` 才取 `current_model_sha256()`，`reuse=False` 时把空串写进 `vec_meta`，导致下一次自动重嵌因指纹不一致又全量一遍。现恒取当前权重指纹；`tests/test_embed_questions.py` 的 `test_run_reuse_false_forces_full_reembed` 补断言（reuse=False 后 meta 指纹非空，紧随的增量重嵌 `reused=2/embedded=0`）。
- **复核记录**：`docs/74-性能与资源评审复核-2026-12-23.md`（P1-2 暂缓原因：需连改 localrag；P2-1 前置是 `mj-chunk-repair` 实读 `doc_contents.content`，当日后续处理解决并落地；P2-2 当日后续落地）。
- **P2-1 检索库瘦身（后续处理，跨 `mj-chunk-repair`）**：先改 `mj-chunk-repair` 不再读 `doc_contents.content`——`Config` 新增 `md_root`（缺省从 `rag_db` 向上找 `20-题库MD`），`_primary_contents` 按 `md_rel` 从磁盘读 md（越界/缺失按空串，截断 200000 字与旧口径一致），`db_counts.doc_chars` 按磁盘现算（生产 `probe` 22,214,642 字符与旧 `SUM(length(content))` 逐字相等）。本仓 `build_db`：`doc_contents.content` 固定写空串、不再读 md 全文；`questions_fts` 改 external content（`content='questions', content_rowid='qid'`），全部 flush 后跑 FTS5 `integrity-check`；`verify_ledger.g4_index` 改查 `questions_fts_docsize`（external content 下 `SELECT rowid FROM questions_fts` 读的是 `questions` 本身、恒等）；`retire_questions` plan 改查 `_docsize`、保留先删 FTS 再删 `questions` 的顺序（新测试验证索引不残留且 `integrity-check` 通过）。测试：`test_build_db.py` +1、`test_verify_ledger.py` +1、`test_retire_questions.py` +1。**生产副本实测**：194.1 MB → 150.4 MB（清空 content + VACUUM）→ **129.0 MB**（external FTS 重建 5.0 s + VACUUM），−65.1 MB（−33.5%）；5 条查询前 300 条 qid 顺序完全一致。
- **P2-2 门禁不跑两遍（后续处理）**：主路径 / `--swap-only` 在切换前已对影子库实跑同一套门禁，`_stamp_verify_report` 改为接收 `reuse=(sha, gates)`：`os.replace` 后线上库主文件 sha256 与门禁时影子库一致（`_mark_indexed` 只写 `kb.sqlite` 不动检索库）即直接复用第一遍结果，`summary.verify_report` 增 `reused_gates`；sha 不一致（切换窗口内文件被改）照旧对线上库实跑。复用口径由 `_gates_verify_view` 归一：剥离内部 `_` 字段，G9 取 `g9_golden_queries` 在回归比较前保存的无基线快照 `_verify_view`（状态按 PASS 计，不含 `per_query`/`regression_*`，与“不传 baseline 重跑”的报告口径一致）。库指纹仍在 `_mark_indexed` 之后取。生产最近一次 refresh 的 verify_report 耗时 16.8 s（占 91.3 s 约 18%）。测试：`tests/test_refresh.py` +1（sha 一致复用、sha 不一致回退实跑、G9 快照口径），并修订主路径接线测试（`run_gates` 只调一次）。
- **文档一致性同步（2026-12-23 复核后补）**：`docs/19`/`docs/32`/`docs/33`/`docs/72` 补 `vec_meta.model_sha256` 与自动重嵌按题面复用/×1.25 过采样口径；`docs/71` FR-09.7/FR-10.3 同步、FR-10.5 迁移数 34→35（001–035）；`docs/README.md` 的 `docs/72` 迁移范围改 001–035；`docs/18`/`docs/22` 删"暂无增量需求"旧结论。
- **PRD §6 数据/人工遗留对表（2026-12-23）**：按生产 `kb.sqlite` 只读核对更新 `docs/71` §6 与 `docs/70` §六/§14.45——金标 topic 空值实际 **2 条**（`fe69e82aff4317b3`/qid 201272、`aaae8bd2385e81bb`/qid 208277；原 212483 已不在 `golden_labels`）；4 条空答案题（qid 225355/225357/225359/225385）已由 LLM 补答（`answer_state=ok`、`answer_source=llm`，待人工抽查），全库 `ok` 行空答案 0；H1 题干判据改记"评估后不动"（需文档级画像）；Tier B 55 文档/308 题/`ok` 274 补记 2026-12-19 复核**暂停**；`quality` 非空仅 12/17,913（0.07%）。未改生产数据。
- **G4 补 FTS 正文抽样探针（2026-12-23 复核补强）**：`verify_ledger.g4_index` 在行集校验通过后，按 qid 均匀抽样至多 256 条，从现行 `q_text`（无词元退 `a_text`）取 ≥3 字词元做 `MATCH + rowid` 命中检查，缺失记 `fts_content_mismatch` FAIL（detail 增 `fts_probe_checked`/`fts_probe_misses`）；纯只读，`mode=ro` 连接可用，`questions` 无 `q_text/a_text` 列的旧/最小 schema 跳过并记 `fts_probe_skipped`。原因：external content 下直接 UPDATE 正文而索引未重建时 `questions_fts_docsize` 行集不变、FTS5 `integrity-check` 也不重算外部正文词项。测试：`tests/test_verify_ledger.py` +2（正文漂移检出、只读文件库可跑）；线上库只读实测 G4 0.6 s、256/256 命中。
- **验证**：`ruff check` 改动文件全绿；`pytest -q` 全量通过。

## 2026-12-22（提交 `3b6f820` 后 review 收口：`answer_review.apply` 前置校验 + 注释/现行文档对齐）

- **代码缺陷（中）：`answer_review.apply()` 先校验 `confirmer` 再分流**：旧实现只在 docstring 声明"`confirmer` 必须显式且可归因"，函数体未校验——CSV 里既有 `ok` 又有 `bad` 行时先 `ab.reject(conn, bad)` 独立提交写库，再在 `ab.accept(conn, ok, confirmer=…)` 里抛 `ValueError`，程序化调用（非 CLI）会留下"已驳回却整体报错"的半截写入。现入口先 `ab.attribution.require_confirmer(confirmer)`（fail-fast，CLI 行为不变）。测试：`tests/test_answer_review.py` 新增 `test_apply_rejects_bad_confirmer_before_writing`（空/空白/`human`/`assistant-review`/`unknown` 均拒，且 `bad` 行未被驳回、`ok` 行未转正）。
- **注释/文案对齐**：`extract._prepare_rows_preserving_state` 过时注释改为"同 hash 多行 `record_status` 不一致取最保守（retired > excluded > 其余）并记入 `loss_report.status_conflicts`"（与复核 P1-6 实现一致）；`llm_client.require_remote_budget` docstring 改按信任模型表述（非 11434 回环端口按远程处理）。
- **现行文档↔代码一致性补齐**：`docs/72` §1.3 迁移约定与表清单补 `payload_checksum` / `MIGRATION_PAYLOADS` / `KB_ALLOW_PAYLOAD_DRIFT` / `KB_META_DIR` 校验，§2.2 补 `extract` 重抽继承 `record_status` 与 `rejected/toc_noise`（含同 hash 多行冲突取最保守）与 `apply_answer_overlays` 护栏；`docs/33` §4 模块表补 `db.py`/`wlock.py`/`extract.py`/`refresh.py`/`search.py`/`llm_client.py`/`gate.py`/`chunk_gold.py` 的本轮改动；`docs/15` §3.4 补外发信任模型（`is_trusted_local` / `LLM_TRUST_LOOPBACK` 三态）；`docs/19` 分类流程图与口径、`docs/71` FR-02.2 补语义通道单近邻 `cos≥0.95` 门槛与 `n_hits` 留痕。
- **验证**：`ruff check mianjing_kb tests scripts` 全绿；`pytest tests -q` 全量通过（外发审阅行数钉值 `wlock` 337 / `llm_client` 833 不变）；`privacy_scan` / `doc_audit` / `consistency_check --docs-only` / `chunk_regress --fixtures` 均通过。

## 2026-12-22（评审 P0 修复：重抽治理状态继承、发布后门禁退出码、迁移破坏面、写锁防链接、CLI/门禁死代码）

- **重抽继承 `record_status` 与人工结论（P0-1）**：`extract._prepare_rows_preserving_state` 新增 `status_cols`（`record_status`）并纳入 `select_cols`，按 `q_norm_hash` 继承软退役/排除态；"新 `a_text` 非空"分支不再无条件写 `answer_state='ok'`——旧 `rejected`/`toc_noise` 显式继承（034 不变式不再被一次重抽破坏，`reconcile_record_status` 也不会因状态已被翻回 `ok` 而查不出来）；新行显式写 `record_status='active'`，不留 NULL。`apply_answer_overlays` 追加 `record_status NOT IN ('excluded','retired')` 护栏（覆盖表只补答案，不复活人工结论/退役态）。测试：`tests/test_extract.py` +3、`tests/test_answer_overlay.py` +1。
- **`refresh` 切换后门禁 FAIL 不再报 PASS（P0-2）**：`_stamp_verify_report` 返回 `verdict=FAIL` 时，`summary.verdict` 置 `VERIFY_FAIL`、发布清单终态改 `published_verify_failed`、退出码返回 1；不回滚（切换已完成，回滚会丢掉已上线的新库）。旧实现无条件 `verdict=PASS` + `return 0`，自动化只看退出码会把"线上库没过门禁"当成发布成功，而 `build/verify_report.json` 写着 FAIL。测试：`tests/test_refresh.py` +1。
- **破坏性迁移 016 的破坏面全量登记 + 放行/备份进写锁（P0-3）**：`preview_destructive` 新增 `_preview_016_dependents`，把 `question_variants` / `canonical_dependents` / `canonical_questions` 的待删行算进 `unrecoverable_rows`（这些表的 `collection` / `answering_text` 在 `questions` 里没有对应物，删掉不可重建；旧预演只数 `questions`，题行不删时放行门与备份都被跳过）；预演 → 放行判定 → 备份整体移进 `_apply_one` 的 `BEGIN IMMEDIATE` 之内（`_destructive_guard`），不再在锁外判定（旧口径的 TOCTOU：预演读到 0 行 → 不设门不备份 → 别的进程插进重复题 → 锁内 DELETE 照删）。**未改 016 迁移体**——改已发布迁移的函数体会触发 checksum 漂移、已上线库开库即报错。测试：`tests/test_db_migrations.py` +4。
- **写锁文件防链接（P0-4）**：`kb/wlock.py` 新增 `_reject_link_lock_file`；`write_lock` 在 `os.open` 前后各查一次锁文件是否为符号链接/junction（POSIX 另加 `O_NOFOLLOW`），`inspect_lock` 遇到链接按"无法可靠探测"返回 `(None, None)`。旧实现跟随链接，"写首字节 + `ftruncate`"会截断**链接目标**（预置 `build/locks/kb.lock` 即可破坏任意文件；`_reject_links_below` 只查目录链、从不查最终锁文件）。测试：`tests/test_wlock.py` +3；`tests/test_external_review.py` 的载荷行数钉值 282 → 305——`wlock` 属外发只读审阅单元，**该单元需重跑一次外发审阅**。
- **`kb reconcile` 崩溃修复（P0-6）**：`reconcile.main()` 改为 `main(argv=None)`，只解析显式传入的 argv（进程内 `main()` 调用不读 `sys.argv`，避免把 pytest 参数当未知参数）；`cli` 分发统一 `entry(rest)`，旧实现 `main()` 无形参 → `kb reconcile` 必 `TypeError`（`python -m` 仍可用，所以长期没被发现）。新增入口守卫：`COMMANDS` 里每个模块的 `main` 必须能接受一个位置参数。测试：`tests/test_entry_guards.py` +2。
- **`gate --md-dir` 四态台账恢复写入（P0-5）**：旧条件 `not args.no_db and args.audit` 让 `_write_md_dir_ledger` 永不可达（与 docstring、`docs/33` §3 矛盾，按 SOP 跑完以为台账刷新了、其实一行没写）；改为 `--md-dir` 默认写台账、`--no-db` 跳过，台账库不存在时只出报告并告警（不顺势建空 `kb.sqlite`）。测试：`tests/test_gate.py` +3。
- **验证**：`ruff check mianjing_kb tests scripts` 全绿；`pytest tests -q` 全量通过；`privacy_scan` / `doc_audit` / `consistency_check --docs-only` 均通过。未提交、未推送。

## 2026-12-22（评审第二批 P1：影子库 WAL 收口、RAG 过采样上限、行号坐标统一、外发信任模型）

- **影子库 WAL 收口（P1-10）**：`_checkpoint_shadow` 改为返回原因（`wal_checkpoint(TRUNCATE)` 的 busy 不再被忽略），`_write_publish_manifest` 在 checkpoint 未落干净时拒绝写清单；主路径在 `os.replace` 之前补做影子库 checkpoint + `_remove_shadow_sidecars`（旧实现只有 `--swap-only` 路径清影子侧车）。放在清单 sha256 复核之前：checkpoint 真把帧落回主文件时 sha 会变，随后的复核 fail-closed 拦下。测试：`tests/test_refresh.py` +4（含真实 busy 场景：另一连接钉住 WAL）。
- **RAG 向量过采样上限（P1-8）**：新增 `_oversample_plan(limit, post)` —— 补采上限按 `max(VEC_MAX_CANDIDATES, 初始 k × VEC_GROW_HEADROOM)` 取，RAG `pool=300`（初始 k=1200）不再被 512 的声明上限截断，补采循环不再是死代码；`vector_search` 新增 `diagnostics` 形参，如实报出 `vec_k` / `vec_short`（池被截断不再静默）。测试：`tests/test_search.py` +3（含 2,000 行、pool=300 的补采回归）。
- **切题金标行号坐标统一（P1-9）**：`chunk_gold` 的 `line_of` / `_line_col` / `item_bounds` 改用 `line_starts()`（`splitlines(keepends=True)` 口径，与 `chunker._line_starts` 同源），不再只数 `\n`——文本含 `\x0b \x0c \x1c-\x1e \x85 \u2028 \u2029` 时旧口径与 `lines` 下标整体错位，而 holdout 工作纸与 llm_shadow 本来就用 splitlines，人工标注与评分坐标系因此对不上；`predict_lines` 遇这类字符打 stderr 告警。测试：`tests/test_chunk_gold.py` +2。
- **外发信任模型（P1-7，行为变化）**：新增 `is_trusted_local(base, env)` —— 只有 Ollama 默认端口 11434 的回环端点默认算"本机"，其它回环端口（本机端口转发/隧道，如 `ssh -L`、clash 的 `127.0.0.1:7890`、本地反代到公网）按远程 fail-closed：要求 `LLM_ALLOW_CONTENT_UPLOAD`、执行 `redact`、`require_remote_budget` 生效；确知是本机进程时设 `LLM_TRUST_LOOPBACK=1` 恢复本机待遇。`chat` / `_post` / `cfg_is_local` 统一走该判据，信任开关随 cfg 传递（地址判据仍每次按 base 现算，T99 口径不变）。README 同步。测试：`tests/test_llm_client.py` +3。
- **外发审阅载荷**：`wlock`（305 行）与 `llm_client`（819 行）两个被审单元本轮都有改动，`tests/test_external_review.py` 钉值已同步，**这两个单元需重跑外发只读审阅**。
- **验证**：`ruff check mianjing_kb tests scripts` 全绿；`pytest tests -q` 全量通过；`privacy_scan` / `doc_audit` / `consistency_check --docs-only` 均通过。未提交、未推送。

## 2026-12-22（评审复核：两批修复的自查与独立评审收口）

- **写锁句柄级复核（复核 P1-1/P1-3）**：`wlock` 新增 `_assert_fd_matches_path`（`fstat(fd)` vs `lstat(path)` 的 dev/ino），补上 Windows 无 `O_NOFOLLOW` 时"检查后被换成链接"的窗口；`_reject_link_lock_file` 改用 `lstat` 判存在（悬空链接不再被 `exists()` 漏掉，`FileNotFoundError` 视为"还没有文件"、其它 `OSError` 明确报错）；`inspect_lock` 的链接检查提到函数最前面——旧实现对悬空链接返回"无人持锁"，且"本线程已持锁"早退分支会跟随链接读目标内容。测试：`tests/test_wlock.py` +2。
- **refresh 侧车与清单终态（复核 P1-4/P2-3）**：`--swap-only` 改为先 `_checkpoint_shadow` 再删影子侧车（旧实现直接删 `-wal`，未落回主文件的已提交帧会一起丢）；`_mark_publish_status` 新增 `published_verify_failed` 分支（`publishable=False`）与 `status_history` 状态迁移留痕（同一 build_id 二次标记不再覆盖前一个终态）。测试：`tests/test_refresh.py` +1。
- **extract 冲突与审计（复核 P1-6/P2-1/P2-2）**：同 `q_norm_hash` 多行 `record_status` 不一致时取最保守的那个（retired > excluded），不再按 qid 大小静默取一条；`loss_report` 新增 `record_status_conflicts` / `record_status_inherited`（被继承的非 active 状态可见）；`record_status` 用 `or "active"` 兜底（显式 None 不再撞 NOT NULL）；`apply_answer_overlays` 护栏扩到 `toc_noise`（原先只挡 `rejected`）。测试：`tests/test_extract.py` +2、`tests/test_answer_overlay.py` +1。
- **LLM 外发判据收口（复核 P1-1/P1-2）**：`num_ctx` 透传判据与外发授权解耦（按"回环端点"判，本机非 11434 端口不再静默丢上下文窗口）；`LLM_TRUST_LOOPBACK` 升为三态——未设=只信 11434、`1`=信任全部回环、`0`=严格模式连 11434 也不信（防 `ssh -L 11434:…` 把默认端口转发出去）；模块 docstring 同步。测试：`tests/test_llm_client.py` +2。
- **行号口径与性能（复核 P1-3/P1-5）**：`exotic_line_breaks` 补孤立 `\r`（老 Mac 换行 / PDF 抽取产物，旧口径与 splitlines 的差异源之一，之前不告警）；`chunk_errors` 按文档算一次 `line_starts` 传给 `item_bounds`（原先逐 item 重扫全文，O(N·L)）。
- **检索上限与诊断（复核 P2-7/P2-8）**：`search` 新增 `VEC_HARD_CAP=4096` 绝对硬顶（系数让上限随请求线性增长，CLI `--limit` 无上界时仍可能逼近全表）；`vec_short` 改名 `vec_pool_short`（与 refresh 的 `kind: "vec_short"` 同名异义）；`hybrid_search` 仅在 `diagnostics` 非 None 时传 kwarg（兼容固定签名替身）。
- **gate / reconcile（复核 P1-4/P2-10）**：台账库存在性改到写锁内判定，`--audit` 与 `--md-dir` 同口径（库不存在只出报告 + 告警，不建空库）；`reconcile` 的 `__main__` 显式传 `sys.argv[1:]`（`python -m … --xxx` 不再被静默忽略）。
- **外发审阅载荷**：`wlock`（337 行）与 `llm_client`（833 行）钉值同步，**这两个单元需重跑外发只读审阅**。
- **验证**：`ruff check mianjing_kb tests scripts` 全绿；`pytest tests -q` 全量通过；`privacy_scan` / `doc_audit` / `consistency_check --docs-only` 均通过。未提交、未推送。

## 2026-12-22（第三批：迁移指纹覆盖 .sql 载荷、人工背书主体强制、近邻置信门）

- **迁移指纹覆盖 `meta/schema/*.sql`（P1-12）**：`schema_version` 新增 `payload_checksum` 列；`MIGRATION_PAYLOADS` 登记真正 `exec_script(_read_schema(...))` 的 5 个版本（001/004/005/007/008；003 是纯 ALTER、`meta/schema/003_source_spans.sql` 没有被任何迁移读取，不登记）。开库时比对：载荷变了而版本号没升 → 报错（确知库结构与新 DDL 一致时可设 `KB_ALLOW_PAYLOAD_DRIFT=1` 降级成告警）；历史行首次开库补记指纹，并明说"补记前的漂移无法追溯"。`KB_META_DIR` 改走绝对路径/占位符校验（原先相对路径随 cwd 漂移、占位符字面量会被当真）。**未改 `_migration_checksum`**——改它会让所有已上线库的函数体指纹失配、开库即报错。测试：`tests/test_db_migrations.py` +4。
- **人工背书主体强制（P2-13，CLI 行为变化）**：新增 `kb/attribution.py`——`require_confirmer` 要求显式且可归因（拒绝 `human` / `assistant-review` / `unattributed` 等占位值），`require_annotator` 要求显式（agent 批次可写 `assistant-review`）。`batch_label --annotator` 默认值从 `"human"` 改为空，`--golden-load` / `--golden-confirm` 缺主体整批拒绝；`answer_backfill --accept` / `answer_review --apply` 去掉 `git config user.name` 回落，必须显式 `--confirmer`（CLI 缺参数退出码 2）。测试：`tests/test_attribution.py`（新）、`test_batch_label.py` +2、`test_answer_backfill.py` +2；既有调用点补显式主体。
- **classify 近邻置信门（P1-11）**：`neighbor_vote` / `vote_semantic` 结果新增 `n_hits`（进清单与摘要，含 `single_hit_auto` 计数）；语义通道单近邻必须近似重复（cos≥`VEC_SINGLE_HIT_MIN_COS`=0.95）才自动落库，多近邻仍按 cos≥0.85 + conf≥0.6。标题 Jaccard 通道口径不变（单近邻本就靠 `best_jac≥0.9` 的"同题双格式"把关），但把"conf 分母只含命中近邻、单近邻恒为 1.0"写进 docstring 并留痕。测试：`tests/test_classify_vec.py` +3。
- **文档**：`docs/33` §4.1 增 `attribution.py`、§4.2 标注 classify 新门槛、§7 测试地图增 `test_attribution.py`。
- **验证**：`ruff check mianjing_kb tests scripts` 全绿；`pytest tests -q` 全量通过；`privacy_scan` / `doc_audit` / `consistency_check --docs-only` 均通过。未提交、未推送。

## 2026-12-22（第三批收尾：现行 SOP/规格补齐显式主体参数 + `--manual-import` 纳入主体必填）

- **扫描结论（三入口调用点）**：`scripts/` 与 `.github/workflows/` 没有调用 `--golden-load`/`--golden-confirm`/`answer_backfill --accept`/`answer_review --apply` 的脚本；程序化调用只在 `mianjing_kb/` 内部（`batch_label` CLI、`answer_review` → `ab.accept`）。需要补主体参数的是**现行文档里的可复制命令**与一处脚本输出提示。
- **`--manual-import` 纳入写库主体必填（CLI 行为变化，补齐 P2-13 漏网）**：第三批把 CLI `--annotator` 默认值改为空串，但 `manual_import()` 形参仍带默认 `"human"` 且 CLI 直接透传——漏传 `--annotator` 会写 `model="human:"`（空标注人）。现改为 `manual_import(conn, path, annotator="")` 并在入口调用 `attribution.require_annotator`（缺主体返回 `ok=false`、退出码 1、不写库；人工写姓名，agent 产出的批次写 `assistant-review`），`model="human:<annotator>"` 原样落库；`--annotator` 的帮助文案补上 `--manual-import`。测试：`tests/test_taxonomy.py` 改 2 例（补 `annotator`、断言 `model`）+ 新增 `test_manual_import_requires_explicit_annotator`（函数缺省与 CLI 漏传都拒绝、带主体写入 `human:张三`）。
- **脚本提示**：`scripts/golden_todo_csv.py --to-json` 输出的 `next` 改为 `python -m mianjing_kb.batch_label --golden-load <out> --annotator <写库主体>`（旧提示缺 `--annotator` 会直接整批拒绝）；docstring 同步。
- **现行文档补齐**：`docs/15` §3.8 金标命令块补 `--annotator <写库主体>` + 主体必填口径；`docs/19` 图与口径（金标/答案治理两处）；`docs/26` 回灌命令改 `--annotator <写库主体>`（必填，去掉 `[--annotator 姓名]` 可选写法）；`docs/33` 入口表 / 模块表 / 数据表三处；`docs/49` 补「人工背书主体必填」；`docs/71` FR-07.3 / FR-07.6 / FR-08.4 与验收清单；`docs/72` §2.5 / §3.3。模块用法 docstring（`answer_backfill` / `answer_review` / `batch_label`）同步。
- **不改写的历史记录**：`docs/29` 里 2026-12-16 的实跑命令、`docs/62` / `docs/68` / `docs/70` 的执行记录是当时的留痕（例如 `answer_review --apply --source review-fact-20261216` 未带 `--confirmer`），保持原样；按 2026-12-22 之后的口径重跑时须自行补 `--confirmer`/`--annotator`。
- **验证**：`ruff check mianjing_kb tests scripts` 全绿；`pytest tests -q` 全量通过；`privacy_scan` / `doc_audit` / `consistency_check --docs-only` / `chunk_regress --fixtures` 均通过。

## 2026-12-20（Review P3 收尾：临时文件龄期保护、G9 告警待处理事件）

- **备份/快照临时文件按龄期回收**：`kb/db.py` 新增 `STALE_TMP_AGE_SEC=600`、`_is_stale_tmp`、`_cleanup_stale_tmp_files`；`backup_db` / `_mirror_backup` 与 `refresh._cleanup_snapshot_tmps` 改为只清 mtime 超过 10 分钟的 `.db.tmp*` 残留（镜像清理同时跳过当前 pid 临时文件），避免并发备份/镜像复制互删正在写入的临时文件；测试补「陈旧残留被清、龄期内临时文件保留」。
- **G9 回归告警待处理事件**：`refresh._save_golden_baseline` 在 G9 状态为告警级（`regression_warnings` 非空）且无发布 PASS 时保留旧滚动基线，同时原子写 `build/golden_baseline_pending.json`（含告警文本、金标哈希、模式与说明），下次 G9 PASS 发布更新基线后自动删除；返回告警文本进入发布 warnings。`docs/73` 同步。

## 2026-12-20（R3 复核提交 Review 自检修复）

- **G9 WARN 文案分项**：`g9_golden_queries` 的告警详情区分「锚点基线失效」与「弃答判定未生效」，避免无期望查询未做弃答判定时被误报成锚点问题；新增接线测试。
- **对账脚本退出码契约**：`scripts/reconcile_record_status.py` 捕获坏库/权限/备份失败并输出 `ABORT` JSON、退出码 2（与只读发现脏行的退出码 1 区分），不再冒泡 traceback 被误判为 1；新增坏库用例。
- **`spot_audit` NFKC 组合字符口径**：`_norm` / `_norm_indexed` 按 starter + combining（含半角浊点 `ｶﾞ` 等 NFKC 后成为组合字符的码位）分组做 NFKC，修复逐字符归一与整体归一结果不一致导致 `_locate` 定位失败；新增组合字符定位用例。

## 2026-12-20（R3 复核收尾：形态策略分发、G9 弃答回归保护、归档与验收）

- **`chunk()` 形态判定→策略分发**：新增 `ChunkStrategy` 与 `detect_chunk_strategy(lines)` 集中判定 `exam_mode` / `coding_exam` / `qlist_doc` / 题单模式与段落空行阈值；`- ` 列表题单与 `1：` 冒号题单拆为 `_scan_bullet_qlist_lines` / `_scan_colon_qlist_lines` 两个独立策略扫描函数，通用行分类主循环不再叠题单布尔分支；`chunk()` 仅按 `strategy.mode` 分发，`qlist_mode` 与 `_assemble_blocks` 复用 `strategy.is_qlist`。旧新 `chunk()` 对 1,307 篇（eval fixtures + tests fixtures + 生产 `20-题库MD` 1,295 篇）逐篇对比 **0 差异**（其中 6 篇题单文档）；`tests/test_chunk_qlist_shapes.py` 新增策略模式/阈值/独立扫描一致性 3 例。
- **G9 弃答回归与 `relevance_floor` 保护**：`eval_retrieval.evaluate_golden` 在 hybrid 下透出每条查询的 `insufficient` 三态、`best_distance`、`relevance_floor` 与无期望查询统计；G9 对 6 条域外弃答类查询要求 `insufficient=True`（任一条返回结果或判成资料充分 → FAIL；未做弃答判定记 `regression_warnings` 告警）；基线新增 `refusal` 快照（`relevance_floor` + 逐条弃答结果），阈值相对基线变化 → FAIL，需人工放行/重建基线；`seed_golden_baseline.py` 校验并写入弃答快照，`refresh._save_golden_baseline` 持久化到主/历史基线，`_golden_summary` 不透出逐条快照。`docs/15`/`32`/`33`/`73` 同步。
- **评审/落地记录归档与《进度概览》口径**：外部复核归档新增 `2026-12-20-R3复核补丁与遗留项处理.md`，汇总 R3 报告逐项处置、两笔提交、生产对账与验证结果；经检索仓库、复核包 zip 与外部归档均不存在《进度概览》文件，已在归档文档记录口径结论：复核包 `00-复核包说明` 的待续审清单是当前唯一可追溯清单，后续打包须在 `03-进度` 生成单一来源的《进度概览》，避免「余下 2 条 vs 表内 12 项」式不一致。

## 2026-12-20（R3 复核遗留项收口：门禁接线、题单命中留痕、G9 锚点告警、抽检/备份口径、形态分层）

- **G10 双写一致性断言**：`verify_ledger.g10_answer_availability` 新增 `kb_conn` 参数（`refresh.run_gates` / `verify_ledger` 主流程传入事实源）：事实源 `answer_state ∈ {rejected,toc_noise}` 却 `record_status='active'` → 硬 FAIL（防 canonical/频次把脏行当有效题）；反向遗留（已 `excluded` 但状态不再是噪声）只进 WARN 报数；旧库缺列报 `supported=false` 不改判定。`docs/15`/`docs/32` G10 同步。
- **生产库 `record_status` 对账实跑**：只读 dry-run 命中 5 行（qid 199479/201763/201785/201824/215972，即 docs/29 清洗置空答案的 5 条），`scripts/reconcile_record_status.py --apply` 带写锁 + 热备改正为 `excluded`，复查脏行归零。
- **整篇题单门控命中留痕**：`chunk_v2` 返回值透出 `qlist_mode`；`extract` 在 `document_events` 记 `qlist_gate_hit`（同文档幂等），输出新增 `qlist_gate.hits/new_hits/review_required_n/review_sample/hit_docs`，新命中文档前 10 篇（`QLIST_REVIEW_N`）在 stderr 打 `[review]` 提示人工核对切题后再 refresh；`docs/04` §11 补说明。
- **脱敏题单 fixture 入库**：`eval/chunk_regress/fixtures/fixture_qlist_bullets.md` / `fixture_qlist_colon.md`（人工合成 LF，不依赖私有 fixtures），重建 `fixtures_baseline.json`；测试守住门控命中、嵌套要点/`答：`后要点归答案、叙述行附属项不成题，CI 可直接跑。
- **G9 锚点失效升级 WARN + `--rebase-anchor` 留痕**：`golden_regress.compare` 给 skipped 标 `skipped_reason`；锚点存在但因金标重锚/通道升级/可比查询过少不可比时 `check_regression` 产生 warns，`g9_golden_queries` 返回 `state=WARN`（不阻断，写 `regression_warnings`，提示显式重建）；`seed_golden_baseline.py` 新增 `--rebase-anchor`（等价 `--anchor --force` 且必须 `--note` 写明原因，否则退出码 2）。`docs/15`/`32`/`73` 同步。
- **`spot_audit` 口径修正**：去掉分层轮转抽样不成立的「95% 置信区间 ±13%」表述，明确不计算置信区间；`_locate` 两边统一 NFKC + 去空白并保留归一字符→原文下标映射，解决库内题干已归一、原文全角导致「未定位」；`_stored_shapes`/`_doc_meta` 的 `IN (?,…)` 按 500 分批，兼容 SQLite 旧版 999 参数上限。
- **备份/快照小修**：`refresh._snapshot_path` 改 UTC 时间戳（防本地时区/夏令时回拨破坏字典序）；快照与异机镜像清理崩溃残留的 `.db.tmp*` / `.db.tmp-<pid>`；`backup_db` 改为先写 `.<快照>.db.tmp-<pid>`、`quick_check` 通过再 `os.replace`，半成品不再以正式 `.db` 出现在保留策略 glob 里；`backup_db` docstring 注明镜像同步复制会拉长写锁持有时间（默认 fail-closed 不回退异步）。
- **`chunk_regress` 按形态分层出数**：每篇记 `shape`（复用 `chunk_seed.guess_doc_shape` 启发式），结果/基线新增 `by_shape` 分桶（文档数 + 六项指标 + prod 指标），文本输出每形态一行、`--json` 带当前/基线分桶；测试守住分桶与总数闭合。
- **后续收口**：见上方《2026-12-20（R3 复核收尾：形态策略分发、G9 弃答回归保护、归档与验收）》；`chunk()` 策略分发与 G9 弃答回归已落地，评审归档与《进度概览》落点结论已记入外部归档文档。

## 2026-12-20（R3 复核补丁处理：题单嵌套要点归属、门控单次计算、`record_status` 对账）

- **题单模式答案区归属补漏（P1）**：`chunker.chunk` 记录最近一条顶层 bullet 的缩进与是否成题：缩进比题级 bullet 深 ≥2 格（tab 按 4 格）的 `-` 行归入上一题答案区，不再新开题；`答：` 后缩进的 `-` 要点同样留答案区；叙述/技能父行下的子条目不成题。整体同缩进（相对缩进 0）的题单不受影响。`tests/test_chunk_qlist_shapes.py` +6 例；用补丁前 `chunker.py` 实跑，其中 5 例失败（用例确实能抓到缺陷）。
- **题单门控只算一次（P2）**：`chunker.chunk()` 返回值新增 `qlist_mode`（两条返回路径都带），`chunk_v2` 直接复用，不再用 `md_text.splitlines()` 另一套行集重判。本机只读扫描生产 `20-题库MD` 1,295 篇：两套行集门控判定 0 差异（命中 4 篇），4 篇命中文档 `chunk_v2` 结果与补丁前逐题一致。`tests/test_chunker.py` 纯函数期望同步 `qlist_mode=False`。
- **`answer_state` 与 `record_status` 对账（P2）**：`answer_state.status_inconsistencies` 只读统计「`answer_state ∈ {rejected, toc_noise}` 却 `record_status='active'`」（会被 canonical/频次当有效题）与反向遗留「已 `excluded` 但状态不再是噪声」（只报告、不自动复活）；`reconcile_record_status(conn, apply=)` 同 034 迁移口径修复前者（幂等，不碰 `retired`）。新增 `scripts/reconcile_record_status.py`：默认只读、发现脏行退出码 1（可接门禁）；`--apply` 先拿写锁并热备 `pre-reconcile-record-status` 再写库，入口走 `configure_utf8_stdio`。
- **两处附带修复**：`answer_backfill.reject` 不再把 `retired` 降级为 `excluded`（与 `apply_state` 同口径）；`_now_ms()` 进程内严格递增，同题同毫秒连续驳回不再撞 `q_reject_log(qid, created_at)` 主键（原版随机失败）。`tests/test_status_reconcile.py` +7 例（含 cp1252 重定向输出兜底）。
- **文档同步**：`docs/04` §11 补对账脚本用法（先只读 dry-run，再 `--apply`）。

## 2026-12-20（设计/核心代码进度复核报告处理：路径边界、状态同步、抽检口径、快照命名与 SOP）

- **`spot_audit` 路径边界（P1-01）**：库内 `md_rel` 统一经 `kb.paths.safe_join` 定位、`open_verified` 句柄级校验读取；单文件读取上限 `MAX_SOURCE_BYTES`（8 MiB）、单条摘录上限 `MAX_EXCERPT_CHARS`（600 字符）；`..`/绝对路径/Windows 盘符/UNC/越界符号链接与 junction 一律拒绝并给出拒绝说明，**校验失败不换根重试**。`tests/test_spot_audit.py` 补 13 项（穿越/绝对/盘符/UNC、目录链接与文件软链越界、不回落第二根、超大文件拒绝、正常摘录有界）。
- **抽检口径（P2-02）**：`spot_audit.sample(..., scope=)` / CLI `--scope active|governance` 区分「当前题目质量抽检（active）」与「分类治理抽检（excluded/retired）」；JSON 与工作表记录抽样范围、样本总体（总题数、各 `record_status` 数量、可抽数量）、实际抽样量；治理抽检分层加入 `record_status`。抽检原文读取同时修掉越界漏洞。
- **状态写入统一入口（P2-01）**：新增 `answer_state.apply_state(conn, qid, state)`：更新 `answer_state` 同时同步 `record_status`（`toc_noise`→`excluded`，已 `retired` 不降级，人工 `rejected` 不被覆盖）；`answer_state.backfill` 与 `repair_answer_stem` 均改走该入口，修复 ghost→toc_noise 时 `answer_state=toc_noise` 而 `record_status=active` 的双状态不一致。补 ghost→toc_noise 与 retired/rejected 保留测试。
- **回滚快照唯一命名（P2-04）**：`refresh._snapshot_path` 改用微秒时间戳，撞名（同微秒/时钟冻结）顺延 1µs，文件名保持单一格式、`_snapshot_gc` 字典序仍等于时间序；补同微秒连续两次快照不覆盖测试。
- **文档同步（P2-03/P1-02）**：`docs/04` §10 改为现行 advisory lock 口径（锁文件常驻、文件存在≠锁被占用、用 `wlock.inspect_lock` 检查、禁止手工删改锁文件）；§11 同步 `spot_audit --scope`/总体统计与 `apply_state` 状态同步；`docs/71` 更新日期并注明 2026-12-16 数字属历史时点、现行门禁以代码与 `docs/15`/`docs/32` 为准。G9 硬门文档口径已在 2026-12-19 统一并由 `consistency_check --docs-only` 兜底（37 项通过）。
- **复核确认已修复项**：P2-05 异机镜像备份已为 `.tmp` + 大小/sha256 校验 + `os.replace` 原子发布、失败清理临时文件；`backup_db` 时间戳已为微秒级。

## 2026-12-20（复核自修：题单模式答案行归属）

- `chunker.py`：`- ` 列表题单 / `1：` 冒号题单遇到 `RE_ANSWER_LEAD`（`答：`/`答案：`/`解析` 等）后的正文留在上一题答案区，不再被拼进题干或当 section 丢弃；遇到下一条题单行/轮次标题/小节标题时复位。
- 测试：`tests/test_chunk_qlist_shapes.py` 新增冒号题单/列表题单带答案行 2 例；全量 pytest 通过。
- 文档：`docs/33`、`docs/40` 补 `chunk_holdout.py --out` 冻结清单覆盖保护与 `--force` 说明。

## 2026-12-19（holdout 冻结清单覆盖保护）

- `chunk_holdout.py`：`--out` 写入前检查目标是否存在且为冻结清单（`eval/datasets/manifest.json` 中 `immutable=true` 的路径，或默认 `eval/chunk_gold/holdout_seed.json`），命中则拒绝覆盖并提示换新文件名或显式 `--force`；新增 `--force` 开关。
- 测试：`tests/test_chunk_holdout.py` 新增冻结文件拒绝覆盖 / `--force` / 非冻结文件放行三例。

## 2026-12-19（面经清单影子重抽评估：续段消费 / 段落边界 / 粗体小节 / 叙述行收紧）

- `chunker.py` 题单模式细化（仅影响命中的 7 篇整篇题单，普通文档基线不变）：
  - 折行续段加入 `consumed`，组装时不再被当成答案首行丢失（`answer_head_dropped` 归 0），也不再算丢行；题单文档中题间轮次/小节标题不计入 `head_drops`（仍进 leftovers）。
  - 续段允许 `code` 类行（修复样本 08 含 `3->2->1` 的续行未并入题干）；新增 `_qlist_para_gap`：按文档主导行间空行数决定段落边界阈值，PDF 每行双空行仍接续折行、普通单空行文档双空行截断尾部叙述。
  - 粗体小节行（`**C++基础**` 等）按 section 处理，不再拼进题干；叙述 bullet 补充“基本上/以下应该/一面等/面LZ/没有…背景/面试官自述”等识别（去掉“了解”豁免）。
- 测试：`tests/test_chunk_qlist_shapes.py` +3 例（粗体小节与叙述 bullet、PDF 双空行续段、双空行段落边界）。
- 影子重抽（生产库副本 `build/shadow_qlist_1219/kb.sqlite`，未动生产库）：5 篇正常提取 158 题（`0f303aef` 18、`80c8bde2` 55、`a8308492` 21、`ba40c1a6` 29、`e30ca481` 35）；`1a42ebca` 为已退役镜像（exclusions 拦截），应走保留方 `da2d2e19`；`da2d2e19` 因既有 1 条 excluded 题关联的 `label_facts` 触发 `state_loss_blocked`，后续已按 `docs/73` 以 `--snapshot-state --allow-state-loss` 重抽并仅把该 fact 标 `orphaned_at`（不删行），操作留痕见会话落地记录。

## 2026-12-19（面经清单两类漏题形态修复：`- ` 列表题与 `1：` 冒号编号）

- **整篇题单门控（`chunker.py`）**：
  - `- ` 列表题单 `_is_bullet_qlist_doc`：列表行 ≥6、占非空行 ≥40%、轮次/章节标题 ≥2、其他编号题 ≤2；全库只命中 5 篇（`e30ca481` 等 ZERO_BOTH_STRUCTURED 面经清单）。命中后列表项成题，叙述行（含“我/自己/全程…”）与技能罗列行不成题；单空行分隔的折行续段并入题干，连续空行（段边界）、问号收尾后的短行/短标签不接续。
  - `1：`（NFKC 后 `1:`）冒号编号题单 `_is_colon_qlist_doc`：编号从 1 连续、≥2 题、过半带提问语义、其他编号题 ≤2；全库只命中 2 篇（样本 11 的 docx/pdf）。命中后冒号行成题，折行续段同口径并入题干。
  - 题单模式跳过 D2 代码碎片终检（题干含 `3->2->1` 等示例时不再误杀并入上一题答案）；非题单文档口径不变。
- **测试**：`tests/test_chunk_shapes_1219.py` 的 08/11 两条 strict xfail 翻为通过并补“叙述行不成题”断言；新增 `tests/test_chunk_qlist_shapes.py` 5 例（两类题单、普通文档不触发、`->` 示例保留、非题单仍拦代码碎片）。
- **回归**：生产 `chunk_regress --check` 与 `--fixtures --check` 与基线完全一致（题 9220 / 8695 等各项不变，7 篇受影响文档不在 29 篇基线内）；`chunk_gold --score-legacy` 仍为 `87/98=0.8878`、边界 `65/72=0.9028`。

## 2026-12-19（复核跟进包：G9 锚点基线/金标哈希、切题漂移报告与形态 fixture）

- **G9 回归门补强（`golden_regress.py` / `refresh.py` / `scripts/seed_golden_baseline.py`）**：
  - 固定锚点基线 `build/golden_anchor.json`（`seed_golden_baseline.py --anchor` 生成，不随发布更新）：均值降幅 >8pp 或逐条变差 >20% 且 ≥3 条 → FAIL，抓「每次降一点、累计降很多」的棘轮漂移；滚动基线缺失时仍比较锚点，坏锚点判 FAIL。
  - 基线记录金标文件 sha256（统一 LF）；金标集重锚/变更后判不可比（发布后重建），旧基线无哈希时照常比较并提示。复核包补丁两处漏判已修正：通道降级判定先于金标哈希检查（金标变更不掩盖向量表丢失）；滚动基线缺失不跳过锚点比较。
  - 不可记分查询（无期望项 no_answer 题）在 G9 details/summary 点名（`unscorable=N`），不判分；`no_answer_false_positive` 在 hybrid 下几乎恒 False，未接入门禁。
- **只读漂移报告 `scripts/chunk_drift_report.py`**：对每篇 `processed` 文档用生产 `extract.text_of` + `_rows_from_text` 重切并与库内题数比对，打 `STALE_FEWER / STALE_MORE / ZERO_BOTH_STRUCTURED / GIANT_ANSWER / UNREC_NUMBERED / ALL_INACTIVE`；不写库不改语料。补 `tests/test_chunk_drift_report.py`。
- **形态回归 fixture `tests/test_chunk_shapes_1219.py`**：样本 01/03 两条防回退锁 + 08（`- ` 列表题）/ 11（`1：` 冒号编号）/ 03 内联粘连 / 01 跨页碎片 4 条 strict xfail（只接 `AssertionError`）；原文放 `tests/fixtures_private/shape_1219/`（已 gitignore，缺失整文件 skip）。
- **文档**：`docs/15`/`32`/`73` 同步锚点基线、金标哈希、不可记分点名与漂移报告用法。

## 2026-12-19（梳理复核收尾：夜间 BGE CI 修复、抽检 trusted 来源对齐、构建告警清理）

- **夜间 BGE CI 修复**：`bge-integration.yml` 在哈希运行时锁之后补装 `pip install -e ".[dev]"`（与 `ci.yml` 对齐，补 pytest）；修复 12-15 `d9550f4` 改用 runtime 锁后连续 5 次 `No module named pytest` 的空转。
- **`audit_stem_repair` trusted 来源对齐**：`--trusted-sources` 默认由 `manual,llm,human` 改为 `llm,llm_unverified`（对齐 `docs/72` 的 `answer_source` 枚举：`''` 原文、`llm_unverified`/`llm` 模型补答、`llm_refused`/`llm_error` 无答案；新增人工来源命名时同步），补默认值单测；`docs/04` §11 同步口径。
- **放行留痕收紧**：`refresh` 只有 G9 真的触发放行（`detail.regression_accepted` 存在）才在 `refresh_log.jsonl` summary 与基线 note 里记 `golden_regression_accepted`；传了 `--accept-golden-regression` 但本次未回归不再误记，补测试。
- **构建元数据**：`pyproject.toml` 的 `license` 由 TOML 表 `{ text = "MIT" }` 改为 SPDX 字符串 `"MIT"`，`build-system` 抬到 `setuptools>=77`，消除 setuptools `project.license` 弃用告警。

## 2026-12-19（外部评审补丁 4：G9 接线补强与阈值回放）

- **G9 回归比较改为显式 `baseline_path` 开关**：`g9_golden_queries` 不传 `baseline_path` 不做回归比较、不返回 `per_query`（发布后 `_stamp_verify_report` 的 `run_gates(online)` 因此不再拿新基线和自己比，也不把 50 条逐条明细塞进 `verify_report`）；主路径与 `--swap-only` 显式传 `build/golden_baseline.json`。
- **放行开关留痕**：`--accept-golden-regression` 原因至少 8 个字符（不足在拿锁前返回 ABORT/2）；回归 FAIL 提示带放行用法；原因写入发布清单 `golden` 摘要与 `refresh_log.jsonl`（`golden_regression_accepted`），`--swap-only` 复核时以本次实跑结果更新清单摘要。
- **基线历史**：发布成功且 G9 PASS 后由 `_save_golden_baseline` 写 `build/golden_baseline.json` 并在 `build/golden_baselines/` 留历史（最近 10 份，清理最旧）；写失败只进 warnings，不回滚已完成切换。
- **阈值回放实测**：`INTEGRATION.md` 原回放脚本 `ER.load_queries("eval/golden_queries.yaml")` 传字符串会抛 `AttributeError`（需 `Path(...)`）；修正后在现网只读回放 `rollback/` 4 份库（12-16/12-18/12-19/online）均 hybrid 0.5341、44 条可记分、逐条 0 变化（无回归、无误报），旧快照无需手工加载向量扩展（`search._con` 已自动加载）。12-15 快照不在 `rollback/` 且金标口径已变，无法回放 0.6023→0.5341。
- **文档核对**：评审提到的 `docs/73`/`docs/71`/`docs/33` G9 WARN 措辞与矛盾已在上一轮统一（`consistency_check --docs-only` 兜底），本轮只补原因长度/历史基线/verify_report 口径。

## 2026-12-19（本会话提交复核修复）

- `db._mirror_backup`：`mdir.mkdir` 移入异常保护内，`KB_BACKUP_MIRROR_MODE=warn` 时镜像根目录不可创建也只告警不阻断（补测试）。
- `spot_audit.sample`：内部抽样键 `doc_shape_persisted` 不再写入输出记录（补测试）；`scripts/backfill_doc_shape.py` 读取时把解析根传给 `extract.text_of` 做句柄级校验；`scripts/seed_golden_baseline.py` 复用 `refresh.GOLDEN_MIN_RECALL` 单一常量。
- `golden_regress.check_regression`：区分「基线不存在（首次跳过）」与「基线文件存在但损坏/非法（FAIL，需用 `seed_golden_baseline.py` 重建）」，避免坏基线静默关闭回归门（补测试）。

## 2026-12-19（文档形态持久化 + 迁移 035）

- **新增迁移 `035_doc_shape_columns`**：`source_documents` 增加 `doc_shape_guess`/`doc_shape_confidence`（启发式候选，非人工 gold 标签）。新增 `scripts/backfill_doc_shape.py`（dry-run 默认，`--apply` 先备份再回填）；`spot_audit` 优先读该列并按 `(doc_shape_guess, answer_source, answer_state)` 分层，输出 `doc_shape_source`。现网 `kb.sqlite` 已迁移/回填 1,295 篇（integrity ok），补迁移/回填/分层测试与 docs/04/29/32/33。

## 2026-12-19（G9 基线初始化脚本）

- **新增 `scripts/seed_golden_baseline.py`**：对已发布库只读重跑 Golden Query（按 `vec_questions` 自动选 hybrid/kw），校验全审、无 stale/hidden、Recall@5≥0.40 后原子写入 `build/golden_baseline.json`；已有基线默认拒绝覆盖（`--force` 才重建）。已在现网 `面经库.db` 生成基线：hybrid，44 条可记分，Recall@5 0.5341，与 `verify_report.json` 一致。补单测与 `docs/73` 说明。

## 2026-12-19（抽检补 doc_shape 形态候选）

- **`spot_audit` 补形态画像**：每条抽检记录附 `doc_shape_guess`/`doc_shape_confidence`（复用 `chunk_seed.guess_doc_shape` 启发式，仅作参考、非 gold 标签，不参与分层抽样以免遍历全量原文），JSON/Markdown 汇总增加 `strata_by_shape`；补测试。`docs/04` §11 同步。

## 2026-12-19（外部评审报告与补丁复核处理）

- **补丁接入**：外部评审补丁的 `golden_regress.py`（G9 相对上次发布回归门）与 `scripts/audit_stem_repair.py`（题干前缀修复只读抽检）整理入仓；回归条数阈值改为严格「>12% 且 ≥3 条」（最小触发条数 = floor(12%·n)+1），补合成数据单测。
- **G9 回归门接线（P1-4）**：`refresh.g9_golden_queries` 在绝对兜底线 0.40 之外加载 `build/golden_baseline.json` 做逐条 paired 对比：可比查询均值降幅 >5pp 或逐条变差 >12% 且 ≥3 条 → FAIL，通道降级直接 FAIL，金标集大改/通道升级/无基线跳过并说明；发布成功（published）后在 `_stamp_verify_report` 之前更新基线；新增 `--accept-golden-regression "<原因>"` 显式放行并写入门禁 `detail.regression_accepted`。注明 0.6023（12-15）与 0.5341（12-19）口径不同（12-18/19 重锚与可见性收紧），回归一律以基线文件为准。
- **前缀修复安全加固（P1-1/P1-2）**：`repair_answer_stem` 与 `refresh._is_stem_repair` 共用 `quality_rules.answer_stem_repair`（冒号分隔仅在题干像问句或长度 ≥8 时剥离，避免 `HashMap：…` 误删答案首词）；`q_key` 命中 `answer_overlay` 时同步修覆盖表 `a_text`/`a_text_sha256`，不同源则跳过并点名冲突；`--apply` 按文档写 `document_events(kind=answer_stem_repair)` 留痕。生产只读核对：pinned 备份 vs 当前库 265 题（239 条前缀全为换行分隔，无冒号短题干误伤），覆盖表 polluted=0、sha 自洽。
- **G9 文档口径统一（P1-3）**：修正 `docs/73` §5（补「重抽后金标期望 stale/hidden 需先重锚 expect_q_keys 再发布」）、`docs/71`、`docs/19`、`docs/33`、`docs/34`、`docs/15`/`32` 与 `refresh.py` 注释；`consistency_check --docs-only` 新增 REQUIRED_GATES/ENFORCED_GATES 同源、G9 硬门 + 门禁表比对、现行规格文档旧话术扫描（历史实施记录豁免）。
- **其他 P3 加固**：`shrink_guard` 对非修复导致的「答案变空」单独设上限（样本 ≥50 时 >0 条即 FAIL）；`backup_db` 异机镜像改为 `.tmp` + 大小/sha256 校验 + `os.replace`，支持 `KB_BACKUP_MIRROR_MODE=warn`，镜像目录同口径分层清理，保留策略排序与分层优先解析文件名时间戳；`spot_audit` 只抽 `record_status='active'`、按 `(answer_source, answer_state)` 分层轮转、输出标注冒烟检查（±13pp）、原文定位优先 span 并用答案开头消歧。
- **SOP**：`docs/04` §11 同步抽检口径、修复联动与镜像语义（失败默认阻断，warn 模式可继续）。
- **CI 一致性**：`bge-integration.yml` 的 `actions/checkout`/`actions/setup-python` 升到 v7（node24），与 `ci.yml` 对齐，避免 Node.js 20 弃用警告。

## 2026-12-19（生产存量题干污染修复、抽检工具、备份镜像与文档自动状态）

- **生产存量 `a_text` 修复**：新增 `repair_answer_stem`（默认只读，`--apply` 先 pinned 热备）：生产库 44 篇文档共 265 题（26 幽灵答案清空并重算 `answer_state`、239 条题干重复前缀剥离）修复，复跑候选为 0；备份同步到异盘镜像目录 `<OFFSITE_BACKUP_DIR>`。
- **发布护栏适配**：`refresh.shrink_guard` 识别“旧答案重复题干→新答案干净/幽灵清空”为 `answer_repaired`，不误判为缩量回归，并补测试。
- **切题基线重建**：`eval/chunk_regress/baseline.json` 按修复后的 chunker 重建（9220 题 / 空答案 1317 / prod 8695），`--check` PASS、`structure_loss 0`。
- **refresh 前独立随机抽检**：新增 `spot_audit` 工具，每次随机抽 N 题并附原文摘录与标签工作表（seed 可复现），流程写入 `docs/04` §11。
- **异机备份配置**：已配置用户级环境变量 `KB_BACKUP_MIRROR_DIR=<OFFSITE_BACKUP_DIR>`，备份自动双写本地与异盘。
- **文档归档与数字自动生成**：`status --write-doc docs/CURRENT_STATUS.md` 自动生成当前状态页（禁止手改）；22 份历史/一次性文档移入 `docs/archive/` 并更新 README 索引与操作手册指向。
- **CI 修复**：`.gitattributes` 为冻结评测数据集（`eval/chunk_gold/*.json`、`eval/rag_eval_dataset_v3.yaml`、`eval/golden_queries.yaml`、`eval/answer_baseline_v1.jsonl`、`eval/datasets/manifest.json`）强制 `eol=lf`，按 LF 规范字节重算 `manifest.json` 的 `sha256`/`size_bytes`，修复 Windows CI detached checkout 下 `answer_baseline_v1` 大小不一致。

## 2026-12-19（G9 升级硬门 + 备份分层/永久快照/异机镜像）

- **`refresh.py` G9 Golden Query 升级为硬门**：50 条金标已 50/50 `reviewed=true`（线上 hybrid Recall@5 0.5341、kw 0.4886）；`level` 由「软」改「硬」，加入 `REQUIRED_GATES` 与 `ENFORCED_GATES`。未全审、stale/hidden 期望项、Recall@5 <0.40 均 FAIL 阻断 `refresh` 切换；G9 补 `detail`/`sql` 字段并随发布后 `verify_report` 落盘。同步更新 `docs/15`/`19`/`32`/`33`/`71`/`README` 与 `tests/test_golden_gate.py`。
- **`kb/db.py` 备份保留策略分层**：`backup_db()` 保留最近 `keep` 份 + 最近 14 天每天最新一份 + 最近 8 个自然周每周最新一份；新增 `label` 参数生成 `*-pinned-<label>.db` 永久快照（`purge_origin --apply` 使用 `pre-purge` 标签）；设置 `KB_BACKUP_MIRROR_DIR` 时自动复制到异机/云盘目录。补分层保留、永久快照与镜像测试。
- **`answer_review.py` 抽检默认随机轮换**：`--seed` 缺省由固定 0 改为随机种子（输出 JSON 带 `seed` 便于复现），仍支持显式 `--seed` 保持可重复；`--state llm` 的文档区间回扫能力保持不变。
- **评测坐标补列级起点与幽灵答案计分**：`chunk_gold` 新增可选 `q_col_start`（同一行多题按（行,列）匹配，预测侧由 span 计算 `col_start`）；金标无答案时预测补出正文记入 `ghost_answer` 且边界判不匹配；同步 `docs/40` 与测试。
- **检索查询日志与反馈入口**：`search` 默认在 `--db` 同目录追加 `query_log.jsonl`（可用 `--query-log` 覆盖、`--no-query-log` 关闭），记录 query/mode/hits/qids；新增 `kb feedback <query> [--qid] [--reason] [--note]` 写入本地 `build/feedback.jsonl`，不改库。
- **复核确认未改项**：`rag_contexts`/契约 2 已携带 `answer_source`（`llm` 来源可被下游降权/标注）；`--prefer-qtype/--prefer-difficulty` 已作为硬过滤替代。生产数据存量 `a_text` 重抽、切题基线重建、异机备份目标目录配置与 50 条金标后续扩样仍待人工/运维执行。

## 2026-12-18（外部评审复核：发布门禁输入哈希、锁收口、脱敏与 holdout 解耦）

- **`refresh.py` 门禁输入改内容哈希**：`gate_inputs` 由 `size_bytes/mtime_ns` 改为 `sha256`+`algorithm: sha256`（含 SQLite 主库与 WAL），`--swap-only` 复验时同尺寸同 mtime 的改写也会拒绝复用旧 PASS；补回归测试。
- **`refresh.py` / `status.py` 移除独立 `refresh.lock`**：并发 refresh 统一由 `kb.lock` advisory lock 拦住，进程强杀由 OS 自动释放，旧 `refresh.lock` 残件不再阻塞或展示；更新测试与 SOP。
- **`llm_client.py` / `kb/mdmap.py`**：POSIX 本地路径脱敏覆盖 `/tmp`、`/var`、`/opt`、`/workspace`、`/root` 等常见目录并更新测试；mdmap 显式剪枝链接目录并计入 `outside_root`，跨平台路径边界一致。
- **`chunk_holdout.py` / `chunk_seed.py` / `chunk_llm_shadow.py`**：holdout 窗口改为 `sha256(doc_hash:text_sha256:holdout-v1)` 确定性抽取，形态启发式与候选分层不再读取 `n_pred`（仅作诊断），切题器改动不再漂移标注样本；补解耦测试。
- **冻结评测数据集清单**：新增 `eval/datasets/manifest.json` 与 `tests/test_eval_dataset_manifest.py`，记录当前评测/种子产物的版本、哈希与冻结状态，原地改动会在 CI 失败。
- **文档同步**：`docs/71` 去掉易漂移的测试模块硬编码计数，`docs/73` 统一 Gate 1「更好或持平」口径，`docs/33`/`docs/40` 更新新窗口与解耦口径。

## 2026-12-18（评审后收紧 gold 标注契约）

- **`chunk_gold.py` 标注字段必填（评审 F-A）**：`unit_type`/`is_question` 由「缺省视为真题」改为必填，缺失任一字段直接报错并指出文档与行号；两字段语义冲突照旧拒绝。此前缺少这两个字段的旧/手写标注集会把 noise 行静默计为 gold，与 `docs/40` 的必填契约不一致；测试统一改用 `_gold_row` 构造齐全字段，并补「缺字段报错」用例。
- **`chunk_gold.py` 校验覆盖被排除行（评审 F-B）**：`score_gold` 在过滤前先收集全部标注行传给 `_validate_gold_annotation`，被排除行（noise/context_only/ignore/exclude）的 `q_line_start`/`a_end_line` 类型、下界与 `doc_hash` 声明照常校验，只是不计分；重复起点仍只在真题集合内检查。补「被排除行非法坐标/未声明 doc_hash 报错」用例。

## 2026-12-17（近期提交 review 修复）

- **`chunk_errors.py` P1 修复**：原先 `collect_candidates` 直接读 raw `chunk_v2` item 的 `weak`/`a_bleed` 字段，而这两个诊断标志只由 `audit_items` 计算，导致 `error_sample_100.json` 中 31 条 `weak_or_fragment_question` 的 `flags.weak` 全为 `false`；改为 `item_flags(q, a, category)` 从题面/归类结果回填，重新生成样本（类别分布不变），补单测。
- **`chunk_holdout.py` P1/P2 修复**：`--dev-seed` 缺失时原先静默返回空排除集（可能把 dev 抽进 holdout），改为报错退出；`--quotas` 拒绝 `<=0`/非整数；`--window-lines < 1` 拒绝；补单测。
- **`chunk_llm_shadow.py` P2 修复（F4）**：`--window-lines <= 0` 原先可生成空窗口，规则与 LLM 起点都为空时 `compare_starts` 返回 `jaccard=1.0` 并计入 `docs_ok`；改为 CLI argparse 拒绝（退出码 2）+ `run_shadow` 入口再校验 `< 1` 抛 `ValueError`，合法窗口的空集约定保持不变；补 2 条单测。
- **`chunk_errors.py` P2 修复（F6）**：错误采样原先不核对 dev_seed 的文本指纹，语料变动后会静默改变候选池；改为抽样前逐篇校验 `text_sha256`（缺失记 `unfrozen`、不符记 `stale`，默认不进入抽样池），新增 `--allow-current-text` 显式按当前语料重采样并在输出标 `frozen_text=false`，输出附 `docs_frozen/docs_stale/docs_unfrozen/docs_unresolved` 与逐篇 `docs_text_sha256`；补单测。用本机冻结语料重跑验证 54/54 篇 `text_sha256` 一致（stale=0、unfrozen=0），`error_sample_100.json` 已按新 schema 重出，候选池 2530、抽样 100 例、类别分布与条目均不变。
- **`chunk_errors.py` P2 修复（F3）**：`item_flags` 原先按互斥主类回填，`ghost_answer + weak` 这类多信号题项的辅助 flags 会被漏成 `false`；抽出 `diagnostic_flags(q, a)`（weak/q_multi/q_tail/q_tail_label/q_label/q_narr/a_bleed/a_ghost 各自独立判定，判据对齐 `chunk_diag.audit_items`），`classify_item` 与输出 `flags` 共用同一份判据；重出 `error_sample_100.json`：候选池 2530、抽样 100、类别与条目不变，仅 2 条样本的 `flags.weak` 由 `false` 变 `true`。
- **`chunk_holdout.py` P2 修复（F5）**：空文本原先记 `window_start_line=window_end_line=1` 但工作纸无行；改为窗口端点 `null`、`empty_text=true`、`window_rule=empty_text`，工作纸显式标「空文本：无标注行」，清单 summary 增 `docs_empty`；`chunk_llm_shadow` 遇空文本记 `status=empty_text`（不调用模型、不计入 `docs_ok`，summary 增 `docs_empty`）；重出 `holdout_seed.json`（25 篇候选与字段不变，仅新增 `docs_empty=0` 与窗口规则说明）；补单测。
- **文档一致性检查**：`docs/73` 的命令参数（`extract --doc-list --snapshot-state`、`remap_state --reattach/--pending`、`canonical`、`refresh --reembed`）已逐项对照 argparse；本轮无须改文档口径。

## 2026-12-17（错误样本扩至 100 例并归类：`kb chunk-errors`）

- **新增 `mianjing_kb/chunk_errors.py`（`kb chunk-errors`）**：只读遍历 `eval/chunk_gold/dev_seed.json` 可解析篇目，按诊断优先级把疑似题项归为 8 类互斥主类（answer_bleed / label_as_question / narrative_as_question / ghost_answer / answer_marker_in_question / multi_question_merged / question_tail_text / weak_or_fragment_question）；固定种子 20261217 从 2530 个候选池抽 100 例，落盘 `eval/chunk_gold/error_sample_100.json`（不含题干/答案文本）与本机 `build/chunk_errors_100.json` 明细。
- **实测分布**：multi_question_merged 39、weak_or_fragment_question 31、ghost_answer 18、narrative_as_question 6、question_tail_text 6；覆盖 24 篇（标题问答 48 项 / 编号题库 31 / 教程叙述 12 / 笔试卷 5 / 面经清单 4）。
- **最大类评估与决策**：39 例 multi_question_merged 多为同一行内的复合追问/并列两问（如「什么是线程池?为什么要使用它?」），并非都可拆的开；`text_of` 1-based 行号坐标下同一行无法无损产出两个独立起点，强改切题器会改写题干/破坏行号坐标并误伤有效合问，因此本轮**不修改 chunker、不改基线**；weak 类 31 例混有试卷有效任务句与答案区编号陈述，需单独人工复核后再定规则。
- **测试与文档**：新增 `tests/test_chunk_errors.py` 3 条（归类优先级、固定种子确定性、CLI 输出不含原文）；`docs/33` 登记命令/模块/测试地图。

## 2026-12-17（LLM 只返回题目起始行号的影子对比：`kb chunk-llm-shadow`）

- **新增 `mianjing_kb/chunk_llm_shadow.py`（`kb chunk-llm-shadow`）**：对 manifest 中文档取与规则同一固定窗口的 `text_of` 行文本，prompt 限定 LLM 只返回 `{"starts":[行号]}`（不返回/不改写原文、不判答案边界）；`parse_starts` 只接受窗口内整数行号，非整数/越界项记 `invalid_start_items` 丢弃；与同窗口 `chunk_v2` 预测起点做 `matched`/`rule_only`/`llm_only`/Jaccard 影子一致度对比，明确不是准确率、不替代人工 gold；输出 `build/chunk_llm_shadow.json`（只含行号与计数，不写库）。
- **测试与文档**：新增 `tests/test_chunk_llm_shadow.py` 3 条（行号校验、对比口径、注入 fake ask 的端到端且输出不含原文）；`docs/33` 登记命令/模块/测试地图，`docs/40` §3.3.1 增补影子对比口径。**未实际调用模型跑真实文档**（由 `LLM_*` 配置与低负载要求决定运行时机）。

## 2026-12-17（holdout 候选抽选与窗口标注工作纸：`kb chunk-holdout`）

- **新增 `mianjing_kb/chunk_holdout.py`（`kb chunk-holdout`）**：只读遍历 `source_documents.status='processed'` 且有产物的文档，排除 `eval/chunk_gold/dev_seed.json`；按 `chunk_seed.guess_doc_shape` 分层固定种子抽样；固定窗口规则（短文档整篇；长文档首个预测题前 2 行起 120 行）。输出 `eval/chunk_gold/holdout_seed.json`（仅哈希/特征/窗口，`split=holdout`、`candidate_status=needs_confirmation`）和 `build/chunk_holdout_worksheet.json`（含 `text_of` 行文本的人工标注工作纸，gitignored，不含预测）。
- **实测**：非 dev `processed` 文档 1207 篇可解析；抽中 25 篇（编号题库 6 / 标题问答 5 / 笔试卷 5 / 面经清单 5 / 教程叙述 4；置信度 high 14 / medium 11），与 dev 55 篇无重叠；工作纸 25 篇共 2482 行。未生成 gold 标注，未改切题器与数据库。
- **测试与文档**：新增 `tests/test_chunk_holdout.py` 3 条（窗口、分层确定性、CLI dev 排除/工作纸）；`docs/33` 登记命令/模块/测试地图，`docs/40` §3.3.1 补 holdout 候选口径。

## 2026-12-17（切题逐篇重抽与发布护栏手册）

- **新增 `docs/73-切题逐篇重抽与发布护栏-2026-12-17.md`**：把单篇定向重抽固化为四道 Gate——Gate 0 输入/哈希冻结与只读门禁；Gate 1 影子结果在该篇的题量/空答案/弱题/碎片/结构损失/probe 与形态专项对比；Gate 2 治理字段 `governed_snapshots` 与 `remap_state --reattach` 挂回核对（`lost_fact_hashes` 非零即停、`--allow-state-loss` 非默认）；Gate 3 主库 `extract --doc-list` → `remap_state` → `canonical` → `refresh --reembed` 顺序执行与回滚留痕；附逐篇留痕模板、禁止事项和验收清单。
- **文档导航**：`docs/README.md` 收录取用索引；`docs/33` 维护决策表补逐篇重抽条目。本手册不修改切题器与数据库。

## 2026-12-17（切题评测 dev 种子画像：`kb chunk-seed`）

- **新增 `mianjing_kb/chunk_seed.py`（`kb chunk-seed`）**：把 `eval/chunk_regress/docs.txt` 的 23 篇与旧 `build/_gold_100.json` 的 34 篇（去重后 55 篇）冻成 dev 种子画像。每篇读语料 md → `extract.text_of` 文本，输出 `md_sha256`/`text_sha256`、结构特征（非空行、标题数/标题问句数、非标题编号行/编号问句数、问号数、叙述标记数、答案标记数、`chunk_v2` 预测题数）和启发式形态候选 `doc_shape_guess`/`doc_shape_confidence`；不写库、不含原文或路径，md 不可达记 `unresolved`。
- **实测**：55 篇（可解析 54 / unresolved 1，`5f3ac1c3d1c0dcdf`）；形态候选 `编号题库 16 / 笔试卷 14 / 标题问答 10 / 面经清单 9 / 教程叙述 5 / 未知 1`，置信度 `high 28 / medium 24 / low 3`。落盘 `eval/chunk_gold/dev_seed.json`。`doc_shape_guess` 仅作人工确认候选，不直接当 gold 标签。
- **测试与文档**：新增 `tests/test_chunk_seed.py` 3 条（规则、哈希与 unresolved、CLI 输出）；`docs/33` 登记命令/模块/测试地图，`docs/40` §3.3.1 增补 dev 种子画像口径。
- **注意**：本批只做画像，未生成 holdout、未写穷尽标注集，也未改切题器。

## 2026-12-16（切题金标 v2：旧标注重锚 + 两口径评分）

- **`mianjing_kb/chunk_gold.py`（`kb chunk-gold`）**：新增切题金标工具。`--migrate` 把旧 `build/_gold_100.json` 重锚为 `extract.text_of` 输出文本的 1-based 行号金标（完整归一题干精确唯一 → 题干锚点唯一，多候选时优先用旧答案整段连续命中唯一消歧 → 人工队列；文档侧冻结 `md_sha256`/`text_sha256`/`extractor_version`，答案尾锚点要求整段连续匹配且起点距 q 行 ≤12 行、窗口 ≤400 行，页码/OCR 小差异时退回前缀+尾串兜底，防后文重复句误锚；边界统一为最后非空内容行并跳过尾部页码/`-----` 分隔线）。`--score-legacy` 只报旧金标起点找回率与边界一致率、**不报 P/R**（抽样集不可算 P/R）；`--score --set` 对窗口内穷尽标注集报起点 P/R/F1、边界准确率、按文档宏平均与 `doc_shape` 分组，文本哈希变化即判 stale。
- **实测（第二轮）**：旧 100 行全部自动迁移 `exact_unique 77 / anchor_unique 21 / retired 2`，无 ambiguous/manual；`a_status ok 80 / no_answer 17 / too_short 1`（3 条歧义由答案命中消歧，9 条 `manual_*` 答案边界由前缀+尾串兜底解决）。现行切题器 legacy 基线（33 篇可评、98 条旧金标）`gold_found_rate 87/98=0.8878`、`boundary 65/72=0.9028`；边界不一致 7 条中 3 条是旧标注本身 `wrong/not_question/exclude` 错位，4 条为现行切题器边界争议。落盘 `eval/chunk_gold/legacy_baseline.json`。
- **评审修复（第三轮）**：`score_gold` 增加文档 `status=ok`/`doc_shape`/`split`/窗口校验与 `text_sha256` 必填校验（缺失/变化记 stale），拒绝 `annotation_kind=legacy_migration` 迁移产物、重复起点、`a_end_line<q_line_start` 等畸形标注；`--score` 取消默认 `--set`，必须显式指定穷尽标注集；`_find_answer_end` 支持整段晚命中时仅接受其之前的近邻宽松副本、前缀多位置验证；`score_legacy` 新增 `valid_gold_found_rate`（仅 `correct/minor` 且非 `exclude`，74/77=0.9610）；补充 `a_match`（exact/loose）、`a_status` 的 `too_short` 口径说明、宏平均 `macro_f1`；同步 `docs/40`/`docs/33` 字段与边界口径。
- **文档**：`docs/40` 升 v2（新增 §3.3.1 行号坐标/窗口字段/迁移状态/两口径评分），`docs/33` 登记 `chunk-gold` 命令与模块，`docs/README` 状态改 v2。
- **测试**：`tests/test_chunk_gold.py` 共 10 条，覆盖行边界剥空行/尾部页码分隔线、迁移状态、锚点歧义、答案重锚拒后文重复与宽松兜底、gold 未冻结/未解析/迁移产物拒绝、legacy 无 P/R 与 stale、gold 窗口 P/R/边界/分形态、CLI（`--score` 必须显式 `--set`）。

## 2026-12-16（复核 #7/#14：record_status 软退役 + canonical_dependents 改视图）

- **迁移 `034_record_status_and_dependents_view`**：`questions` 加 `record_status`（`active`/`excluded`/`retired`）并按 `answer_state`（rejected/toc_noise→excluded）与 `source_documents.status`（superseded/absent/rejected/quarantined→retired）回填 + 索引；`canonical_dependents` 改 `question_variants` 视图；`question_freq` 只统计 `record_status='active'`。
- **软退役**：`retire_questions` 在 `questions` 有 `record_status` 时改为标 `retired` 保留行（FTS/向量/变体/候选仍清理）；`canonical` 全量/增量只纳 active 题；`build_db` 排除 retired；G10 分母只排除 retired（rejected/toc_noise 计入，不再因驳回变好看）。
- **驳回增量上限**：`answer_backfill.reject` 同步 `record_status='excluded'`；单次 `--reject` 超过 `max(20, 活跃题量 1%)` 默认 ABORT，需显式 `--allow-mass-reject`；`answer_state` 写 `toc_noise` 时同步 excluded。
- **兼容**：`canonical`/`manifests`/`retire` 在 `canonical_dependents` 为旧表夹具时仍走旧写入；迁移 016 重放跳过视图建表/索引。新增 `tests/test_record_status.py`，更新 `test_db_migrations`/`test_retire_questions`/`test_verify_ledger` 对应断言。

## 2026-12-16（外部复核未收口项：审计链 / 发布缩量保护 / 主键复审 / 同义词 / 词边界 / 文档漂移）

- **迁移 `033_audit_chain`**（`mianjing_kb/kb/db.py`）：`q_reject_log` 加 `q_key`/`q_text` 并按现存 `questions` 回填；`golden_labels_history` 加 `human_confirmed_at`/`human_confirmer`；`question_noise` 存在时补 030/031 的 `answer_confirmed_at`/`answer_confirmer`/`source_batch` 三列。`answer_backfill --reject` 写 `q_key`/`q_text`，`batch_label --golden-load` 覆盖留档写入人工确认两列。
- **发布缩量保护**（`mianjing_kb/refresh.py`）：新增 `shrink_guard`，对比新旧库 `q_key` 题干集合/题量降幅/答案长度缩水（阈值 2% / 1% / 保留 60%，小样本 ≥50 才判），并按 `source_documents.status` 与 `answer_state` 分桶对账；普通发布与 `--swap-only` 均在门禁后执行，失败拒切换。新增 `tests/test_shrink_guard.py`。
- **`label_facts` 主键复审条件换数据源**（`mianjing_kb/batch_label.py`）：新增 `label_facts_pk_review()` 与只读 CLI `--label-facts-pk-review`，JOIN `source_documents` 按 `q_norm_hash` 聚合跨文档多 topic 与短题干；`docs/32` 复审条件同步。
- **同义词表**（`meta/tag_synonyms.yaml`）：删除 `mvcc`/`https`/`三次握手` 三条会把词表独立标签改写的同义词。
- **文件名主题规则词边界**（`meta/topic_rules.yaml`）：`Less/position/fixed/Blob/Layui/jQuery` 与 `HR/QA` 加 ASCII 词边界（修复 `Serverless.md`/`positional encoding.md`/`synchronized...` 误判）；计算机网络规则删除裸「网络」，收窄为明确网络主题词（修复 `神经网络`/`菜鸟网络`/`新浪网络编辑` 误判）。新增 `tests/test_topic_rules_boundary.py`。
- **文档漂移**：`docs/32` 强制门禁「6 道」改为「7 道」并补 `stage_runs` 未落库/迁移号 014 占用说明；`docs/28`/`36` 迁移号 014/018 改为待定并标注占用原因；`docs/72`/`33`/`71`/`README` 迁移范围与 033 字段同步。
- **CI**：`.github/workflows/ci.yml` 新增 `python -m mianjing_kb.consistency_check --docs-only`（不碰库的口径/台账一致性检查）。

## 2026-12-16（复核 F4/F7：answer_overlay 随 q_key 重写迁移 + 孤儿可见）

- **`mianjing_kb/migrate_norm.py`**：`--apply` 同事务把 `answer_overlay.q_key/q_norm_hash` 按 `old_q_key → 新 q_key` 重映射（先挪临时命名空间防 PK 互撞）；被合并删除的重复行与保留行同目标时保留行优先，冲突与未命中写进报告 `overlay_collisions/overlay_unmapped`。
- **`mianjing_kb/qsalvage.py`**：拆题换 `q_key` 时同步搬 `answer_overlay`；目标 key 已有覆盖行则保留目标（`answer_overlay_moved`/`answer_overlay_conflict_dropped` 计数）。
- **`mianjing_kb/answer_overlay.py`**：新增 `--list`（列出覆盖行、对应题 `qid/answer_state`、孤儿键、`sha_ok`、`current_synced`）与 `orphan_keys()`；预览/`--apply` 输出带 `overlay_orphans` 计数。
- **测试**：`test_migrate_norm.py` 新增重映射用例；`test_qsalvage.py` 新增拆分搬移 + 冲突保留目标用例；`test_answer_overlay.py` 新增 `--list` 孤儿用例。
- **`docs/33`**：`migrate_norm`、`answer_overlay` 行同步。

## 2026-12-16（近期提交复核修补：answer_overlay 健壮性与代码地图）

- **`mianjing_kb/answer_overlay.py`**：计划存在 `missing`/`mismatch` 时 `--apply` 默认整体 ABORT（返回 2、不写库），新增 `--allow-partial` 才写入已验证条目；备份提前到 `db.migrate` 之前，写前备份回到写库前 schema。`collect_entries` 不再重复读 CSV。
- **`mianjing_kb/extract.py`**：`apply_answer_overlays()` 跳过 `answer_state='rejected'` 的题，人工驳回不被覆盖表翻回 `ok`。
- **`mianjing_kb/cli.py`**：注册 `kb answer-overlay` 子命令（`cli.COMMANDS`），不再新增游离 `python -m` 入口。
- **`docs/33`**：补 `answer-overlay` 命令表行、§4.6 `answer_overlay.py` 模块行、`db.py` 迁移说明 032、`questions` 写入方。
- **`tests/test_answer_overlay.py`**：新增 mismatch 中止与 `--allow-partial`、`rejected` 跳过两条。

## 2026-12-16（外部复核 P0-1：answer_overlay 覆盖表，人工合并答案重抽不丢）

- **迁移 `032_answer_overlay`**（`mianjing_kb/kb/db.py`）：新增 `answer_overlay(q_key PK, q_norm_hash, a_text, a_text_sha256, batch, note, created_at)`，以稳定身份 `q_key` 存人工择优合并后的答案正文。
- **`mianjing_kb/extract.py`**：新增 `apply_answer_overlays()`；`store()` 在插入新题、重挂 `label_facts` 之后按 `q_key` 把覆盖表答案套回 `questions.a_text` 并置 `answer_state='ok'`，覆盖"新源答案非空则以源文为准"的回退路径。
- **新增 `mianjing_kb/answer_overlay.py`**：从各批 `answer_merge_plan_*.csv` 的 `manual_upgrade` 行导入覆盖表（逐条校验库内 `a_text` SHA256 == 计划 `new_sha256`）；默认只读预览，`--apply` 走写锁 + 写前备份 + 迁移。生产库已导入 13 条（p12-tierb-clean 7 / rest2 4 / rest3 2）。
- **`tests/test_answer_overlay.py`**：覆盖迁移建表、重抽不回退（对照旧行为会回退）、计划哈希校验、CLI `--apply` 四条。

## 2026-12-16（外部复核 P0-2：backup_db 保留策略改按写入时间）

- **`mianjing_kb/kb/db.py`**：`backup_db` 保留策略由 `sorted(glob)`（文件名字典序）改为按 `st_mtime_ns` 排序再截取最近 `keep` 份。原因：`backups/` 同时存在时间戳名 `kb-YYYYmmdd-HHMMSS-ffffff.db` 与自定义标签名 `kb-YYYYmmdd-<label>.db`，字典序里字母名排在数字名之后，实测按名保留 5 份会留下 04:19–15:44 的旧标签备份、误删 17:58–18:44 的四份最新备份。
- **`tests/test_db_migrations.py`**：新增 `test_backup_db_retention_sorts_by_write_time`（字母名最新 + 时间戳名旧的混放用例）。

## 2026-12-16（文档更新：PRD / 数据结构设计 / 代码地图 / 功能流程图）

- **新增 `docs/71-产品需求文档-PRD-2026-12-16.md`**：背景/目标/范围、FR-01～FR-13、NFR、G1–G10 验收矩阵、验收清单、当前基线与已知遗留。
- **新增 `docs/72-数据结构设计-2026-12-16.md`**：两库结构、`kb.sqlite` 22 表 + 2 视图、`面经库.db` 核心表、字段字典与状态/枚举、迁移 001–031 清单、`meta` 规则、不变式与只读快照（`36` 标注为未落库设计提案）。
- **更新 `docs/33-代码地图与维护索引-2026-11-19.md`**：补齐 `kb/` 缺失模块（paths/pdfbudget/csvsafe/textio/textnorm/qtext/docx_safety/atomic）、更新检索/刷新/门禁/答案治理/金标/退役重挂职责与测试地图、清理过期生产数字与 `question_tags` 旧说法。
- **更新 `docs/19-功能流程图.md`**：对齐 `adce3cf` / schema 031，由 11 图扩为 13 图（新增答案治理、题池退役与治理字段重挂、质量回归与验收；更新全链/门禁/转换/抽题/检索/打标/切换/状态机/事实源）。
- **同步索引/口径**：`docs/README.md` 收录 71/72；`docs/32` 更新流程图数、G6b 强制路径说明与现行文档清单。

## 2026-12-16（review 修正：原文答案清理默认预览 + 注释代码行不漏判）

- **`mianjing_kb/answer_backfill.py`**：`--allow-source-answer` 不配 `--apply` 时只读预览（`preview_source_answer_reject`：请求数、存在数、原文答案数、前 10 条样例），配 `--apply` 才真正清空；普通 `--reject` 行为不变。新增 CLI 测试。
- **`mianjing_kb/quality_rules.py`**：`call` 规则的自然语言豁免排除 `//`、`/*`，带中文注释的真实代码行仍判代码片段；补充回归测试。

## 2026-12-16（缺标签池清理工具：显式原文答案驳回 + 方法名误判修正）

- **`mianjing_kb/answer_backfill.py`**：`reject()` 增加 `allow_source_answer` 开关与 CLI `--allow-source-answer`，仅在显式人工清理命令下允许驳回带原文答案的非问题；默认守卫不变，新增测试。
- **`mianjing_kb/quality_rules.py`**：`call` 代码片段规则仅豁免“右括号后跟中文且无代码标点”的自然语言题目（如 `run() 和 start() 区别。` / `wait(long timeout)方法`），新增测试。
- **`meta/topic_rules.yaml`**：补充 `Java 基础`、`HR 与求职`、`AI 与大模型` 三个主题空格别名。

## 2026-12-16（G10：生产库发布 answer_state，驳回题不算空答案）

- **`mianjing_kb/build_db.py`**：生产库 `questions` 表新增 `answer_state` 列并随题发布（`rejected` / `toc_noise` 等人工状态下游可见）。
- **`mianjing_kb/verify_ledger.py`**：`g10_answer_availability` 在生产库带 `answer_state` 列时从空答案分母排除 `rejected` / `toc_noise`（旧库无列保持全量）；新增对应测试。

## 2026-12-16（canonical：合并候选审核出口实测）

- 71 条 `merge_candidates` 人工审核：通过 61、驳回 10，`--apply-candidates` 后 pending 清零、`question_variants` +61；备份 `backups/kb-20261216-mcreview.db`。

## 2026-12-16（答案背书：驳回保留历史确认记录）

- **`mianjing_kb/answer_backfill.py`**：`reject()` 不再清空 `answer_confirmed_at` /
  `answer_confirmer`（保留"最近一次人工确认"的历史，是否有效看 `answer_state`）；
  测试改为 `test_reject_keeps_previous_confirmation_as_history`，`docs/70` §14.1 / §14.13 同步。

## 2026-12-16（chunker：整行加粗的目录条目不再成题）

- **`kb/chunker.py`**：新增 `_strip_toc_emphasis` + `_is_toc_line`（先剥行首尾 `*_` 再匹配
  `RE_TOC`），`_classify_lines` / `_toc_mask` / `_toc_density` 统一走它。起因：pymupdf4llm 把目录页
  转成 `**_12、xxx ....... 5_**`，行尾 `_**` 挡住 `RE_TOC` 的 `$` 锚点，`Spring系列面试题129道`
  34 条目录行被当题目切出、正文 129 道 `## N、` 没抽到。用例
  `tests/test_chunker_precision_rules.py::test_emphasized_toc_lines_are_not_questions`；
  1333 篇 md 实测 `_toc_mask` 改动 0 篇、`_is_toc_line` 新增命中 11 篇（都是整行加粗目录）。

## 2026-12-15（续：Windows 子进程超时杀树的 taskkill 兜底）

- **`kb/proc.py`**：`_kill_tree` / `kill_pid` 的 `taskkill` 调用加 3 秒超时，超时或非 0 时退回
  `Toolhelp32 快照找后代 + TerminateProcess`（`_kill_tree_no_taskkill` / `_terminate`）。
  起因：2026-12-15 实测这台机器 `taskkill /F /T /PID` 卡 61.7 秒才返回
  `ERROR: ... timeout period expired`，被杀的 `python -c "time.sleep(60)"` 自己睡完了才退——
  `run_with_timeout(timeout=2)` 实际耗时 63.6 秒，"超时杀进程"名存实亡；`test_doc_convert_isolation`
  两条超时用例因此失败。兜底保留"杀树"语义（孙进程也要死），新增两条用例：
  超时必走兜底、兜底能杀掉子+孙进程。

## 2026-12-15（第十四轮：复核人留痕 030 + 复核工序工具化）

- **迁移 030 `answer_confirm`**：`questions` 加 `answer_confirmed_at`/`answer_confirmer`。
  `answer_source='llm'` 只说"来自模型且复核过"，**谁在何时复核**原先没有落处——与 028 给金标加
  `human_confirmed_at`/`human_confirmer` 同一个缺口。`accept(confirmer=)` 写背书，
  `reject()` 一并清空（驳回后原背书失效）。`confirmer` 缺省取 `git config user.name`，
  再不行记 `unattributed`，不编造人名。
- **新增 `answer_review.py`**：把 `docs/70` §12.3 的"事实点筛 + 概念抽样"固化成两道工序
  （`--out` 出清单 → 填 `verdict` → `--apply` 分流）。**留空的行一律不动**：没判定≠通过。
  `--state llm` 支持回扫已转正的行（对应 §13.3 的漏扫教训）；`--sample` 带 `--seed` 可复现。
- **正则补盲两处**：`链表达到 8 且容量不小于 64 才树化` 首版没命中（只有"至少/最多"），
  统一成 `不(?:少|小|大|低|高)于`（此前文档写了 `不大于`、代码里并没有）；版本号正则的 `\b`
  在汉字旁失效（`版本为5.3` 不命中，汉字算 `\w`），改 `(?<![\d.])\d+\.\d+(?:\.\d+)?`。
- **首次全扫读数**：`llm` 4,126 条里 **380 条含事实点（9.2%）**，清单落到
  `vibe-coding-review/mianjing-kb/复核清单-llm-20261215.csv`。抽 14 条核：事实错误 **0**；
  但揪出 3 条"题干本身是答案句"，已驳回（`source='review-answer-20261215'`）。
  修正则后复扫 **393 条 / 4,123 条（9.5%）**（+16 条全是版本号漏网），清单已覆盖。
  `llm` 里"无问号且 ≥15 字"1,494 条（36%）混着陈述式正常题与纯答案句，结构判据分不开，
  留作专项。
- `answer_backfill --reject` 新增 `--source`，可按批次标记而不是全归 `manual`；`--source`
  只对 `--reject` 生效，配 `--accept` 直接报错（原先静默忽略）。
- **`answer_review` 的五处 review 修复**：`--apply` 清单不存在改 `ap.error` 而非裸抛；
  判定列容忍全角空格/NBSP（docstring 早已承诺、代码没有）；`--limit` 截断时**先保 sample
  再补 fact**（原先按 `doc_hash` 截断会把抽样整段砍掉），`collect(stats=)` 回填
  `total`/`truncated`/`dropped`，输出新增 `candidates`/`truncated`。
- **`docs/33` 模块表**：补 `answer_review` 与 `answer_backfill` 新通道，修正过期计数（14→16 个
  模块、表尾两行→三行），并按 `docs/48` §4 补「不再扩张」的例外说明。

## 2026-12-15（第十三轮：点名补短题干 + 补答池清零 + 答案小标题边界）

- **`--qids` 显式点名通道**：`pick_by_qids()` 绕过 `MIN_Q_CHARS`（`手写快排`/`自我介绍` 这类
  4–5 字题干），但碎片过滤、`rejected` 排除、写库守卫照旧生效。不做"短题干自动放开"——
  长度判据分不开「技术名词短语」（该补）与「答案小标题」（`受众分析`/`痛点剖析`，不该补）。
- **点 22 条实测：答出 9、拒答 13**。可用 7 条（`手写快排`/`连接池参数`/`数据倾斜` 各两份 +
  `硬件的优化`）转正；2 条错位驳回（`你的优缺点` 答成"作为 AI 助手…"、`优缺点介绍` 答成框架优缺点）。
  13 条 HR 开场题模型拒答，如实留 `llm_refused`，不硬补。
- **修 `reject()` 判空 bug**：守卫写的是 `COALESCE(a_text,'')=''`，而全库口径是 `ANSWER_BLANK_SQL`，
  于是 `a_text='\r'` 的 9 条被当成"有答案不许动"（`rejected: 3 / logged: 12`）。改为
  `OR ANSWER_BLANK_SQL`。**同一类坑（SQLite trim 不认空白字符）本会话第二次踩**。
- **补驳回 ES 篇漏网 5 条**（`219430/219431/219434/219435/219437`）：上一轮只核了 `llm_unverified`
  池，这几条早已转成 `llm`、没进复核池，题干同样是部署建议句。教训：按状态筛会漏"同文档同类题"，
  发现问题要按文档区间回扫。
- **补答池首次清零**：`todo 7` 全是碎片、`todo_after_fragment 0`。`rejected` 46 → 63。

## 2026-12-15（第十二轮：拒绝留痕 029 + 262 条复核转正）

- **迁移 029 `q_reject_log`**：`(qid, reason, source, created_at)` + `idx_q_reject_log_qid`，
  不设外键（重抽后 qid 会变，历史判定仍要可查）。`answer_state='rejected'` 只说结论，
  理由存这张表——上一轮 31 条的依据只在临时脚本注释里，删了就没法追溯。
- **`answer_backfill.reject()` 成为唯一回滚入口**：清正文 + 标 `rejected` + 写日志三件事绑一起；
  守卫"只动 `llm`/`llm_unverified` 或本来就空的行"，有原文答案的题绝不清空。
  CLI 加 `--reject <CSV或文件>`（每行 `qid,理由`，只按首个逗号切）。
- **33 条历史理由回填**（`source='review-2026-12-15'`）。
- **262 条 `llm_unverified` 复核**：先按事实点正则筛 44 条人核、再抽 16 条概念题，
  驳回 13 条（Nginx 指令、Spring 回滚规则、Dubbo 默认负载均衡、Eureka 保护阈值、HashMap 树化
  条件等），其余 249 条 `--accept` 转 `llm`。`llm_unverified` 归零；`rejected` 46 条。
- **code review 顺手补的守卫**：`accept()` 只转正有正文的行（空壳转正会逃出 G10 硬判据）；
  `reject()` 跳不存在的 qid（不写孤儿日志）；`_UPDATE_GUARDED` 加
  `answer_state NOT IN ('rejected','toc_noise')`（选题到写回之间状态可能被改）；
  `answer_state.backfill()` 的 `REJECTED` 由 f-string 拼 SQL 改参数化；`--accept`/`--reject`/`--stats`
  互斥（原先静默丢掉后一个）。

## 2026-12-15（第十一轮：补答放量 262 条 + rejected 状态 + 口头拒答判据）

- **新增 `answer_state='rejected'`**：人工判定不补答。`classify()` 不产出它，只由回滚脚本写入；
  `pick_targets` 的默认 states 不含它，`answer_state.backfill()` 全库重算时跳过它。
  起因：第九轮回滚把状态改回 `boundary_gap`，正好落进补答白名单，**9 条里 7 条被重新补了一遍**。
- **口头拒答判据**：`_looks_like_refusal()` 在答案开头 60 字内识别拒答措辞
  （`无法回答/并非一道/该文本并非/描述模糊/表述不完整/请补充…`）。哨兵 `NO_ANSWER` 之外的
  两例整段说明曾被当答案写库（`218010`、`223877`）。用例锁正反例（正常答案末尾提"信息不足"不误杀）。
- **XML 判据加强**：`<servlet-name>dispatcher</servlet-name>` 这类"标签+内容"原先漏判，
  现在只要含标签且无问号/疑问词即判 `xml_tag_only`（补 `216472/216478/216486/219715` 四例）。
- **放量实录**：10 批共 327 行（262 答案 + 34 拒答 + 31 事后回滚）。抽查问题集中在
  「事实错误 9 / 文档要点句被判对错 8 / 碎片 14 / 口头拒答 3 / 答案荒谬 2」，其中第一批问题率
  36%（9 条来自同一篇 ES 优化建议文档），该批标 `rejected` 后降到 3–5%。
  工作库空答案 1,380 → 1,118，补答池 416 → 40（剩 31 条 <6 字短词条 + 9 条碎片）。
- 文档：`docs/70` §十一记录两个缺陷、问题分布表与下一步建议。
- 验证：`ruff` 全绿；`test_answer_backfill.py` 43、`test_quality_rules.py` 12 passed。

## 2026-12-15（第十轮：碎片题干先筛 + 未复核标记 + 来源纳入 G10）

- **补答前置筛碎片题干**：`quality_rules.fragment_q_reason()` 只判"切题从中间断开"的形态痕迹
  （纯 XML 标签、以分隔标点/虚词 `的而并或被把` 开头、右括号多于左括号、悬空连词结尾）。
  `pick_targets` 默认 `skip_fragment=True`，`--keep-fragment` 可关；工作库池子 367 条跳过 9 条。
  首版规则含 `就/都/了/和/与` 开头，实测误杀 7 条正常题（`就你申请的这个职位…`、
  `了解哪些开源中间件?`、`与临时表的区别是什么？`），已收回。
- **补答写入口径拆分**：模型答案写 `answer_source='llm_unverified'`，人工复核后
  `--accept <qid,...|文件>` 转 `llm`。留痕用来源字段本身，不加新列/新迁移；历史 `llm` 行不动。
- **G10 加来源维度**：detail 出 `by_source` / `source_detail`；硬判据「`llm_unverified` 必须有
  正文」，软判据「未复核占已答 >20% → WARN」。旧库缺列只记 `why` 不改判定。
  **不给拒答率设阈值**——`llm_refused` 本身无答案，占比恒等于该批空答案率，已被分层阈值覆盖，
  首版加的 0.10 软线实测必然与 4.5% 八股硬线同时触发，属重复判据，已删。
- 文档：`docs/15` G10 规格补来源判据；`docs/70` §十记录判据、误杀修正、状态机与验证。
- 验证：`ruff` 全绿；`test_verify_ledger.py` 62、`test_answer_backfill.py` 31、
  `test_quality_rules.py` 10 passed；生产库 `verify_ledger` G10 PASS
  （源文档 15,062 / `llm` 3,766 / `llm_refused` 894，`refused_ratio` 0.0464）。

## 2026-12-15（第九轮：空答案补答实跑 + 哨兵修复 + `answer_source` 落库）

- **"未归因"口径对齐**：`answer_state --only-missing` 现在把 `missing` 与 `''` 一并视为未归因
  （原先只认 `''`，判据修正后 `extract` 新写的 `missing` 行全被跳过），
  `answer_backfill.pick_targets` 默认 state 池加 `missing`。归因实跑写入 1,352 行，
  补答池 147 → 416。
- **补答实跑 58 行**（本地 `qwen3.5:4b`，concurrency 2）：10 条批 answered 8 / refused 1、
  50 条批 answered 43 / refused 6，合计 0.98 s/题。抽查发现 4 类问题，见下两条。
- **哨兵判定修正**：`_ask()` 原先只判 `text.startswith("NO_ANSWER")`，模型把哨兵写在句中
  （"…信息不足，仅输出一行：NO_ANSWER"）时整段说明被当答案写库（`218010`）。
  现在正文含哨兵即按拒答处理。用例 `test_run_treats_sentinel_inside_text_as_refusal`。
- **`answer_source` 进发布库 schema**：`build_db.py` 的 `questions` 加 `answer_source TEXT`，
  `q_sql` / INSERT 同步；`search.rag_contexts` 的 context 增加 `answer_source`，
  由独立 `_answer_sources()` 查询回填，**只有** `OperationalError` 且消息含列名（旧库缺列）
  才降级空串。用例 `test_rag_contexts_exposes_answer_source`。
- **回滚 9 条不该入库的补答**：1 条事实错误（`216189` 去哪儿上市时间，模型编成 2009-08-27
  NASDAQ，实际 2013-11-01）、5 条 XML 标签碎片题干、2 条句中残句、1 条哨兵泄漏；
  回滚带 `answer_source='llm'` 守卫，只清本轮 LLM 写的行。
- **发布**：19,722 题不变，`questions` 带 `answer_source`（`''` 15,062 / `llm` 3,766 /
  `llm_refused` 894）；G10 全局 0.0692 → 0.0679、八股 0.0306 → 0.0295、场景 0.1171。
- 验证：`ruff` 全绿；`pytest` 全量 **1,819 passed / 5 skipped / 6 xfailed**；
  `doc_audit` 74 份、`privacy_scan` 0 命中、`consistency_check` 全项、`chunk_regress`
  基线一致；快照 `面经库-20261215-214110.db`。
- **遗留**（`docs/70` §9.8）：碎片题干应先退役再放量补答；事实性错误目前只能人工抽查，
  LLM 补答是否加"未复核"标记未定；`answer_source` 尚未纳入门禁口径。

## 2026-12-15（第八轮：空白答案判据 + answer_state 定标 + 检索侧 has_answer）

- **空答案判据修正**：`TRIM(a_text)=''` 在 SQLite 里只去空格，`a_text='\n\n'` 的空壳全漏判
  （生产库 1,017 → 1,364 行，八股分层 0.012 → 0.0306）。判定统一到
  `mianjing_kb/kb/db.py:ANSWER_BLANK_SQL`（显式 `\t\n\r空格`），G10 /
  `answer_state.summary` / `answer_backfill` 三处共用——原来后两者也看不见这些行，
  补答永远选不到它们。
- **G10 阈值按修正后的基线重算**：全局 0.08 → 0.09、八股 0.03 → 0.045，其余分层不变。
  首版阈值是"漏判口径实测 + 40% 余量"，判据修正后按同一条规则重算，门禁看到的是多 347 行
  真实空答案，比原来更严（`docs/70` §8.2）。
- **`extract` 对全新行写 `answer_state`**：旧实现只在"旧行存在且新答案非空"时写 `ok`，
  全新行直接跳过 → 空答案留 NULL，与"未知"不可区分。现在按 `a_text` 实际内容定标
  （`ok` / `missing`），与 G10 同判据。用例 `test_store_labels_new_row_answer_state_by_actual_text`。
  `test_store_allows_unmatched_recomputable_state_with_audit` 的期望随之改为"重算而非继承"。
- **`rag_contexts` 加 `has_answer`**：空白答案的 `answer` 统一 strip，并给出 `has_answer=False`，
  消费方按它分流；`llm_smoke` 的 RAG 评测把无答案条目排除出参考资料（空壳进 prompt 会让模型
  顺着编，`grounded` 失真）。工作库回填 269 行 `answer_state='missing'`。
- **评估后不改**：`d471fb88a08825d2`（历年百度笔试题面试题集总）不做 md 重排重抽——离线实测
  "半句"只从 75 降到 65，而题数会从 64 涨到 153，净变差；该卷的 `N：` 同时表达大题/小题/选项，
  行级判据分不开（`docs/70` §8.5）。`annotator` 历史值不动，人工直填批次改用 `human:<批次>`。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` **1,815 passed / 6 xfailed**；
  `chunk_regress --check --fixtures` 基线一致；`refresh` published（19,722 题，
  G1–G5 + G8 + G10 PASS、G9 WARN，快照 `面经库-20261215-212143.db`）。

## 2026-12-15（第七轮：金标回灌 + 人工确认留痕 + 智力题文档治理）

- **G6b 的 topic 分母口径**：原 `topic_acc = n_exact / n` 把"topic 没判"的行按"预测≠空串"判错，
  qtype/difficulty 都有空值过滤、topic 没有。现在 topic 的准确率/CI/同族/矩阵/偏差校正只在
  `topic_gold` 非空的行上算，另出 `topic_judged` / `topic_unjudged`；全未判时 `topic_acc=None`
  且判 WARN（判不了≠通过）。`matched` 与 `n` 仍报全部匹配行。
- **`golden_load` 允许"只判一维"的行入库**：`topic_verdict=skip` 不再丢弃整行（写 `topic_gold=''`、
  verdict 沿用原值），三维全 skip 才丢；只跳 topic 的行**照样计入 10% skip 额度**，堵住
  "全标 skip 绕开防注水线"。返回体新增 `topic_skipped`。
- **迁移 028 `028_golden_human_confirm`**：`golden_labels` 增 `human_confirmed_at` / `human_confirmer`，
  与"谁写库"的 `annotator` 分开存。新增 `batch_label --golden-confirm <清单|CSV> --annotator <确认人>`
  （`golden_confirm()` / `golden_hashes_from()`）：只写这两列，不动 gold、不动 `annotator`，
  拒绝空确认人与不在 `golden_labels` 的 hash，重复确认幂等；纳入 `write_action` 写操作审计。
  注意 `--golden-overwrite` 走 `INSERT OR REPLACE` 会清掉确认列，重灌后需重跑确认。
- **G6b detail 增 `human_confirmed`**（有确认时间的行数），并在 `topic_acc is None` 时给出
  `topic_unjudged_note` 说明为何不可判。
- **数据侧**（不属于代码变更，读数见 `docs/29` §0.2）：3 条只差 qtype/difficulty 的人工金标按新口径入库
  （`loaded 2`，另有 1 条三维全空未入；1 条 hash 冲突按 overwrite 语义跳过）；119 条金标补人工确认；
  《技术面试常见智力题》md 按题干重排（`# ` → `N. `、拼回硬换行、页断并题）后定向重抽 + 打标 +
  `refresh --reembed` 发布（19,689 → 19,722 题）。
- **评估后不改**：切题器"H1 被硬换行的题干"判据（全库 43 篇命中，CyC2018 28→491 明显劣化，
  行级谓词分不开 Q&A 型与大纲型，见 `docs/70` §4.2）；`answer_state` 对新行空答案留 NULL 的缺口
  （记入 `docs/70` §七，不影响 G6c）。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` **1,812 passed / 6 xfailed**；
  `chunk_regress --check --fixtures` 与基线一致（24 题）；`doc_audit` 74 份通过；
  `privacy_scan` 0 命中；`consistency_check` 全项通过；`refresh` 门禁 G1–G5 + G8 + G10 PASS、G9 WARN。

## 2026-12-15（第六轮：code review + 代码/文档一致性核对）

- **修 G1 三库对账的崩溃**：`_count()` 缺表返回 `None` 的守卫没生效——紧接着 `n_ledger_q - n_out_q`
  直接 `TypeError`。G1 是强制硬门，崩掉会连带 `verify_ledger` / `refresh` 整条链失败。现在差额显式判空，
  补用例 `test_g1_survives_kb_without_questions_table`。
- **收窄两处过宽兜底**：`eval_retrieval._live_qnorm` / `_live_full_keys` 的 `except Exception` 会把锁冲突、
  语法错、缺表统统吞成"没判过"，`expectations_checked` / `doc_keys_checked` 静默变 false，死期望与
  doc_hash 漂移都不再报。改成只对 `sqlite3.OperationalError` 且确实是缺列时降级（与
  `question_set_hash` 同口径），补两条用例。
- **门禁表述对齐**：G10 进强制门已有一阵，但"当前口径"描述仍写 `G1–G5 + G8`。统一改为
  `G1–G5 + G8 + G10`：`refresh.py`（模块说明/流程/用法/`run_gates`/`check_gates`/`_stamp_verify_report`/
  argparse）、`build_db.py`、`rebuild.py`、`verify_ledger.py`、`README`；文档 `docs/15`（§2.1 第 4 条 +
  §2 顶部注明 G9 在 refresh 内、合计 11 道）、`docs/19`（正文与流程图节点）、`docs/22`、`docs/28`、`docs/33`。
  历史运行记录与复盘保持原样（记的是当时的口径）。
- **评估后不改（记账在 `docs/69` §10.3）**：`q_norm_hash` 仍按全量 NFKC（改指纹=改 `q_key`，会打挂金标）；
  G9 在向量不可用时静默按 kw 跑却仍报 `mode=hybrid`（需接 `diagnostics`）；`question_set_hash` 的
  `ORDER BY k` 对同键行不稳定（生产两库 `q_key` 重复组均为 0，暂不触发）。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` **1,804 passed / 6 xfailed**；`doc_audit` 73 份通过；
  `privacy_scan` 0 命中；`consistency_check`（含生产库读数）40 项通过。本轮只改代码与文档表述，
  **没有数据变更、未跑 refresh**（线上库无需重建）。

## 2026-12-15（第五轮：⺓ OCR 误识清零，改源文件 + 外科手术 + refresh）

- **修掉最后一处部首残留**：`20-题库MD` 里 `技术面试常见智力题` 的"什⺓帽子"（OCR 把"么"认成 `⺓` U+2E93）
  改成"什么帽子"（1 个字符，文件字节数不变），同步 `kb.sqlite` 同一行（`qid=214060`），再跑 `refresh` 落线上。
  线上库含 `⺓` 的行 **1 → 0**，FTS 检索「什么帽」能命中该行。
- **没有走"重抽该文档"**：dry-run + 影响面评估显示，重抽会写出 **17 题**（现有 11 题）——新增 8 条碎片
  （`8。为什么呢?` / `孩的概率是多少?` 等）、**删掉 2 条现有题**（qid 214063 / 214064）、并把打标重置成
  `八股`/`场景` 且 `topic` 清空。另：`state_loss_blocked` 只在真跑时统计，**dry-run 验不了状态丢失**。
  因此改为外科手术式（只改那一行的 `a_text`），题集、打标、治理状态全不动。
- **同步输入指纹**：`document_products` 的 `md_hash` / `input_size` / `input_mtime` 更新为新 md，
  `needs_work()` 由 true 变 false——否则下一次 `extract --incremental` 会因 md 变更自动重抽该文档并删题。
  该文档"库里 11 题 vs 当前切题器 17 题"是**既有分歧**，本轮未动，已记入 `docs/69` §九。
- **refresh 结果**：`vec.kind=copied`（`q_text` 未变，未 reembed）、G1–G5/G8/G10 全 PASS、G9 WARN、
  published；题数 19,689 / 向量 19,689 / `doc_contents` 1,323 不变；快照 `面经库-20261215-193305.db`
  留在 `rollback/`（GC 清掉了最早的 `面经库-20261215-180231.db`）。金标复跑指标不变
  （hybrid 0.6023 / 0.4701 / nDCG 0.5130，域外误命中 0.0，`stale=0 / reanchored=0`）。

## 2026-12-15（第四轮：剩余遗留项评估后按推荐处置）

本轮只做评估与校验补口，**未改检索口径、未跑 refresh**；线上库与指标不变。

- **期望项存活校验扩到完整键**（`eval_retrieval.py`）：新增 `_live_full_keys` / `_expected_full_keys`，
  报告增 `doc_keys_checked` 与 `reanchored_expectations`（带 `live_q_keys`，提示该归一题干现存于哪些文档）。
  金标写的 `doc_hash` 已退役、但归一题干仍在库内时，记成"重新锚定"警告——**不剔除、不改退出码**
  （recall 按 `q_norm_hash` 匹配，指标不受影响），CLI 打印提示，`--strict-expectations` 仍只对
  `stale_expectations` 生效；`refresh.g9` 的 details 带上 `reanchored_expectations=N` 供人工复核。
  生产库复跑：`stale=0 / reanchored=0`，指标不变。
- **n-gram 降级层 24 项截断：评估后保留上限**。实测金标 50 条无一条触发（最大 18 项）；
  上限 24/48/96 三档耗时无差别（93~103 ms）；49 字查询不截断（38 项）时 top10 有 6 条变成无关题
  （OR 项变多稀释 bm25）。结论是放宽会变差，截断保留为噪声护栏——把"截断＝只检索前半句"写进
  `ngram_terms` docstring，并加 `tests/test_search.py::test_ngram_terms_caps_at_max_and_keeps_head` 锁住。
- **其余三项遗留评估后维持现状**（详见 `docs/69` §九）：金标 `reviewed` 仍不代标（人工审核清单复核仍与
  线上库一致，hybrid top5 完全命中 25/50）；`⺓`(U+2E93) 那处 OCR 误识不改源文档（已定位到
  `qid=214060` / `eee6e81dbe776a96`，在答案的"什⺓帽子"）；金标不扩样（扩样须配人工审核）。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` **1,801 passed / 6 xfailed**；
  `privacy_scan` 0 命中；`doc_audit` 73 份通过；生产金标复跑指标不变（hybrid 0.6023 / 0.4701 /
  nDCG 0.5130，域外误命中 0.0），`--strict-expectations` 退出码 0。

## 2026-12-15（第三轮：code review + 文档一致性复核的修复）

本轮只做审计与修复，**未改检索口径、未跑 refresh**；线上库与指标不变。

- **`question_set_hash` 兜底收窄**（`embed_questions.py`）：原 `except Exception` 会让任何 SQL 错误静默退回
  "只算身份键"的弱指纹，正好放行"向量旧、题面新"的错配。改为只捕获 `sqlite3.OperationalError`
  且错误信息含 `q_text`（缺列）时才退回，其余错误抛出。
- **`hybrid_search` 降级路径补 `rrf`**（`search.py`）：无向量表 / 向量不可用时返回行原先缺 `rrf` 键，
  与主路径契约不一致（下游读 `row["rrf"]` 会 KeyError）。现在每行都带 `rrf`（基线 0.0 + 偏好奖励）；
  `tests/test_search.py::test_hybrid_degrades_to_kw` 同步改为断言 `rrf == 0.0`。
- **CLI JSON 不再泄漏内部字段**：`kb search --mode hybrid` 的每行原先带 `_qnorm_hash` / `_duplicates`
  （`_dedupe_by_qnorm` 写在 row 上、输出未剔除）。现在只在 CLI 输出边界剔除 `_` 前缀字段，
  库函数返回值保留（rag 管线与测试依赖）。
- **`eval_retrieval._search_kwargs`**：`qtype` / `difficulty` 与 `topic` 口径统一——只有显式 `filter_*`
  才下推硬过滤，标注字段不再自动变过滤（原先仍是 `item.get("filter_qtype", item.get("qtype"))`）。
  现存金标 50 条与夹具都没有这两个字段，指标不变。
- **期望项存活校验补口**：① 校验范围从 `expect_q_keys` 扩到 `relevance` 的正分级键（原先只用 relevance
  标相关项的题会绕过校验，死键静默记 0 分并虚高 IDCG）；② `_live_qnorm` 空键集改返回 `None`——
  原先返回空 set 会让 `expectations_checked` 报 `true`，等于声称"已校验"而一个键都没查。
- **注释 / 展示串修正 3 处**：`verify_ledger.ENFORCED_GATES` 注释"6 道"→"7 道"；
  `refresh.GOLDEN_MIN_RECALL` 注释改用终值实测（kw 0.4659 / hybrid 0.6023，kw 相对 0.40 约 14% 余量）；
  G10 的 `sql` 展示串改回真实执行的 SQL（原串含中文破折号、不是合法 SQL，只进报告展示不执行）。
- **文档过期修正 3 处**：`docs/README.md` 的 69 条目仍写"本轮未跑 refresh"，改为已跑三次 refresh 的现状；
  `docs/32` §4 中间快照加"已被 2026-12-15 refresh 覆盖"注记（历史数字保留不改）；
  `docs/69` 第 30 行"kw 域外 0/6"标注为修复前读数（修复后 4/6，见 §七）。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` **1,799 passed / 6 xfailed**；
  `privacy_scan` 0 命中；`doc_audit` 73 份通过；金标复跑指标不变（hybrid 0.6023 / 0.4701 / nDCG 0.5130，
  域外误命中 0.0，`stale_expectations` 0，`expectations_checked: true`），`--strict-expectations` 退出码 0。

## 2026-12-15（第二轮：遗留项评估与处置 + 第三次 refresh）

- **kw 相关性下限：评估后决定不加阈值**。实测三个候选信号都无法把域外与域内分开
  （"只走 n-gram 兜底层"域内 59% / 域外 67%；top1 bm25 区间重叠；词项覆盖率域内最低 0.17 落在域外区间内），
  硬凑阈值会误弃 3/40 域内。改为**堵降级漏口**：`hybrid_search` 降级成纯 kw 或调用方关闭下限时，
  diagnostics 写 `relevance_checked: false`；`rag_contexts` 的 `insufficient` 变三态
  （`True`/`False`/`None`=没判过），不再静默返回 `false` 谎报"资料充分"；CLI `--mode kw` 输出
  `relevance_checked: false`。纯 kw 的检索行为未改。
- **`⺩`(U+2EA9) → `王`**：逐条核对线上 9 处出现全部是扑克牌题的"小王/大王"，无一处是玉；第三次 refresh 后
  部首残留从 10 字符降到 **1 字符**。`⺓`(U+2E93) 仍不映射（1 处 OCR 误识"什⺓帽子"，按 Unicode 语义映射会改坏原文）。
- **金标期望项 doc_hash 漂移**（生成人工审核清单时发现）：存活校验只看 `q_norm_hash`、不看 `doc_hash`，
  「Spring 里用了哪些设计模式」2 条的完整键已失效但指标不受影响；已改指 `5f97801529d6416f`。
  指标复测不变（hybrid 0.6023 / 0.4701 / nDCG 0.5130 / 域外误命中 0.0）。
- **金标 50 条人工审核清单**已生成（仓库外）：`vibe-coding-review\mianjing-kb\2026-12-15-mianjing-kb-金标50条人工审核清单.md`。
  agent 不代标 `reviewed`。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` **1,799 passed / 6 xfailed**；
  `privacy_scan` 0 命中；`doc_audit` 73 份通过；三次 refresh 硬门全 PASS。

## 2026-12-15（refresh 落地：部首映射表补全 + HashMap 死期望改指 + 两次 refresh）

- **修复首版归一器的漏洞**：CJK 部首补充块（U+2E80–U+2EFF）**没有 NFKC 兼容分解**，首版只做 NFKC 等于没处理。
  第一次 refresh 后实测线上仍残留 4,409 字符 / 24 码位 / 1,151 个字段行。`kb/textnorm.py` 补显式映射表
  （Unicode `CJKRadicals.txt` 18.0 逐条照抄 + 按字符名与语料上下文核对的 8 条），并新增 `tests/test_textnorm.py`。
  **故意不映射**歧义码位 `⺩`(U+2EA9) / `⺓`(U+2E93)——映射错等于改坏原文。
- **HashMap 2 条死期望改指现存题**（用户授权"处理"）：exact → `34cf2454aebfe34d:8b1954aa57287894`、
  short → `5f97801529d6416f:2c7446345d90e25f`；`--strict-expectations` 退出码 0，仍标 `reviewed: false`。
- **跑了两次 refresh**（18:02 / 18:13），均 `vec.kind=auto_reembed`（`question_set_hash` 含 `q_text` 所致，符合预期），
  G1–G5/G8/G10 全 PASS、G9 WARN，原子切换后旧库在 `rollback/` 可回滚。
- 线上终值（k=10）：kw Recall@5 0.4659 / MRR 0.3116；hybrid **0.6023 / 0.4701**、nDCG 0.5130、域外误命中 **0.0**；
  线上库 19,689 题 / 19,689 向量 / 1,323 篇 `doc_contents`，部首残留仅 10 字符（歧义码位）。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` **1,794 passed / 6 xfailed**；`privacy_scan` 0 命中；
  `doc_audit` 73 份通过。
- 已知局限：kw 通道没有相关性下限（`RELEVANCE_FLOOR` 标定的是向量距离），纯 kw 对域外查询仍返回结果（误命中 0.6667）。

## 2026-12-15（外部评审复核 + 全部 P0/P1 落地，见 `docs/69`）

- **门禁**：新增 **G10 答案可用性**（空答案率按 `qtype` 分层，全局 ≤8%），进 `verify_ledger.ENFORCED_GATES`
  与 `refresh.REQUIRED_GATES`（强制硬门由 6 道变 7 道）；G1 detail 增 `three_db_reconcile` 三库对账；
  G9 改按影子库是否有 `vec_questions` 选 hybrid/kw、失效期望项一律 WARN，`GOLDEN_MIN_RECALL` 0.10 → 0.40。
- **检索**：`search` 新增 n-gram OR 第三级降级、相关性下限弃答（`RELEVANCE_FLOOR=0.85`）、
  融合后按归一题干去重、`quality` 覆盖率守卫（`QUALITY_MIN_COVERAGE=0.01`）、qtype/difficulty 偏好加权
  （`PREFERENCE_BONUS=0.004`）；CLI 增 `--relevance-floor` / `--no-relevance-floor` / `--prefer-qtype` / `--prefer-difficulty`。
- **口径**：`eval_retrieval` 的 topic 只在显式 `filter_topic` 时下推硬过滤，新增期望项存活校验与
  `--strict-expectations`；金标 6 条 `filtered` 查询补 `filter_topic`、3 条 GET/POST 期望项重新锚定。
- **文本归一**：新增 `kb/textnorm.py`，`build_db` 写库前与 `search` 查询侧对**康熙部首 / CJK 兼容汉字**同口径归一
  （生产库 2,207 题 = 11.21% 受影响）；`embed_questions.question_set_hash` 扩到含 `q_text`，防止题面变化后 refresh 静默拷旧向量。
- **切题器**：`chunk()` 抽出 5 个纯函数（行分类 / 水印 / F1-1 去重 / D1 题干回接 / 答案切分组装），
  **788 → 579 行、236 → 156 分支，判据一行未改**；全量差分（生产库 1,314 篇 / 39,538 块）逐篇比对**差异 0**，
  `chunk_regress --fixtures` 仍 PASS（题 24 = 基线 24）。
- **测试**：新增 `eval/retrieval_fixture/` + `tests/test_retrieval_fixture.py`（检索回归夹具，kw `--min-recall 0.93`）；
  `test_golden_gate` / `test_refresh` / `test_search` / `test_verify_ledger` 随口径更新。
- 验证：`ruff` 全绿、`pytest --ignore=tests/integration` **1,788 passed / 6 xfailed / 0 failed**、
  `privacy_scan` 0 命中、`doc_audit` 73 份通过、`chunk_regress --fixtures --check` PASS。
- **本轮未跑 `refresh`**：生产检索库仍是旧行为，修复在下次 refresh 生效；下次 refresh 因 `question_set_hash`
  含 `q_text` 必然 reembed（约 19,689 题）。
- 文档：新增 `docs/69`，`docs/29` 增 §0.3 三库对账恒等式，`docs/32` §2 门禁表与 G9 阈值同步，`docs/15` 增 G10 行。

## 2026-12-15（复核：T44 收口、R10 随 T90 收口、排期表按现状重写）

- T44（外部审计 84 条）：`docs/67 §三` 原写"44 条已处置、其余 ~40 条未验证"已过时。核对方式——
  取 `docs/63` §二表格与 §七之后正文的全部 `#编号` 求并集，对 1–84 求差集，**缺口 0 条**；
  另抽查 `kb/db.py:49 ro_uri`(#67)、`kb/paths.py:82/357/395`(#14)、`kb/csvsafe.py`(#15/42/53)、
  `requirements.runtime.lock.txt` 的 `--hash`(#7)、`llm_client.scrub_secret` / `probe_provider.scrub`(#24/33/68)
  均在代码里。边界：原始 `NEEDS-VALIDATION.md` 已不在本机，无法逐字重读审计原文做二次复现，
  所以结论只到"无落单候选"，不等于逐条技术认可。
- R10（切题器/指标四小项）改标"已收口"：解码顺序收进 `kb.textio`、`_local_outline_mask` 按行号缓存、
  `textmetrics.metrics()` 单遍出三项、同题去重保位用例——都是 T90 ①–④ 落的，不再是"待复核"。
- `docs/67 §四 建议排期` 整段重写：原文列的"R2/R3/R7 下一批、R1/R6/R9 同批、R5 待拍板"全部已执行完，
  当前真实剩余只有 T20（金标 177/500）与 T27（人工判断）、T23/T75（环境与费用）、T88 锁名（拍板）、
  T61/T70（只差标关闭）。
- 本轮无代码改动，未动生产库与检索库。验证：`ruff` 干净、`pytest --ignore=tests/integration`
  **1,774 passed / 0 failed / 18 skipped**、`doc_audit` 72 份通过、`privacy_scan` 0 命中、
  `chunk_regress --check` PASS（9,226 = 基线 9,226）、`rebuild --check-only` 通过。

## 2026-12-15（T113 收尾：两条重复文档在台账与磁盘上退役）

- 口径：`541e8a8a2bcd0318`（763 题）与 `65c8c775b1c6f540`（171 题）的题干 hash 与兄弟文档完全重合
  （763/763、171/171），退役只减少"同一内容的重复行"，不动去重题数、canonical、标签与检索口径。
- 台账：`retire_questions --apply` 删 934 题 + `canonical_dependents`/`question_variants` 各 934 行，
  914 簇 `recompute_canonical`（删 0 簇）；`document_products` 删 2 行（1,551 → 1,549）；
  `questions` 21,539 → 20,605。两次写前热备份 `backups/kb-20261215-124126-732587.db`、
  `…-124139-135200.db`。
- 检索库：`refresh --reembed` PASS（G1–G5/G8），19,689 题 / 19,689 向量 / 205.5 MB 不变——
  这 934 题原本就在发布池外；快照 `rollback/面经库-20261215-125028.db`。`verify_ledger` PASS。
- 磁盘：旧名图片 945 张（核心讲 729 + 5.0 216，123.8 MB）+ `build/lazyimg_backup/题库_综合_JavaGuide面试突击版5.0.md`
  送回收站；兄弟文档 729 / 216 张图片与 md 引用完好。
- 有意保留：`source_documents` 2 行（`superseded`，行永远在）、`document_events` 1 行、
  `gate_results` 1 行、`question_noise` 里这 2 篇的 102 行隔离记录。
- 口径记录：`docs/29 §0.0.2` 记退役前后现测表，`docs/67 R11` 补退役段。

## 2026-12-15（T113 收口：`chunk_regress` 回归集换成员，不再指向被改名的 md）

- 症状：`chunk_regress --check` FAIL（题 10,522 → 8,742、`prod_questions` 9,794 → 8,258），两篇报
  "镜像缺失"——`document_products.md_rel` 指向的 md 在磁盘上已被改名/移动。用落地前备份复跑读数逐字
  一致，属既存问题，与当天定向重切无关。
- 处置：不改台账 `md_rel`（会谎报来源），改回归集成员。`541e8a8a2bcd0318`（核心讲，763 题）**摘掉**——
  同书异版 `74976f50a5f7b858`（核心手册，763 题）已在清单，`docs_meta.json` 早有 `dup_group` 决定；
  `65c8c775b1c6f540`（5.0，171 题）**换成** `715b6ce70403d4c3`（5.0 暗黑版，171 题），兄弟不在清单，
  替换保住版式覆盖。
- 侧车加"退役登记"约定：`docs_meta.json` 保留旧 hash 条目并带 `retired` / `retired_reason`，
  新条目用 `replaces` 指回旧 hash；顶层 `note` 说明该约定。
- 基线重建：清单 24 → 23 篇，其余 22 篇 12 项计量 + `md_hash` **零漂移**；总题数 10,522 → 9,226
  （差额 1,296 恰为被摘掉那篇）。`--check` PASS、`--fixtures` PASS（24=24）、`pytest -q` 退出码 0。
- 未动：台账里两条陈旧 `document_products` 行与其 934 题仍与兄弟行重复，退役属数据删除待单独授权。

## 2026-12-15（T41 首批定向重切落生产：53 篇，台账 21,436 → 21,539）

- 批次 A：12-10 的 43 篇拦截清单 `--snapshot-state` → 退出 0，`state_loss_blocked 0`、`label_facts_lost 0`；
  台账 21,436 → 21,460（SpringMVC 6→21 等）。
- 批次 B：12-11 带事实的 10 篇 `--snapshot-state --allow-state-loss` → 落快照 27 条（9 篇）、丢 14 条事实；
  台账 → 21,539。
- `remap_state --reattach --apply`：matched 1 / unmatched 26，`pending` 27 → 26；`batch_label
  --mark-orphan-facts-apply` 新标 14 行（孤儿 34 → 48，只标不删）。
- `kb refresh --reembed`：G1–G5/G8 PASS（G9 软告警），检索库 19,689 题 / 19,689 向量 / 205.5 MB，
  原子切换，快照 `rollback/面经库-20261215-054739.db`；`verify_ledger` 0 fail。
- 口径：存量与当前切题器的 2.4 倍差（21,539 vs 51,467）**未消除**，本轮只吃定向受益的 53 篇；
  `docs/29 §0.0.1` 记现测值，`docs/67 §三 T43` 记落地序列与热备份路径。

## 2026-12-15（T43 机制在真实数据上演练；T41 定向重切范围收敛）

- 演练在 `kb.sqlite` 的 `backup_db` 热备份副本（`build/drill-t43-20261215/`）上做，生产库零改动
  （21,436 题 / `governed_snapshots` 仍 0）。
- 批次 A：12-10 的 43 篇拦截清单 + `--snapshot-state` → 39 篇无变化、4 篇重切（+24 题），只丢 1 条
  不带 `label_facts` 的旧题。**该批拦截已不复现**（L3 修法把被吞子题救回，题文又能对齐）。
- 批次 B：12-11 全量 `rebuild` 真正带事实的 10 篇 → 4 篇替换、6 篇仍拦（卡在"`label_facts` 失去最后
  引用"，机制明确不覆盖）；落快照 10 条。
- `remap_state --reattach --apply`：matched 1 / unmatched 9，`pending` 10→9，`applied_how=ratio`、
  `applied_score=0.8696`，字段补回新题。未匹配形状为"截断半句 / 两题粘连 / 带答案尾巴"，不调阈值硬挂。
- 文档：`docs/67 §三 T43` 加演练段（含两批数字与限制），台账 T43/T41 段同步。

## 2026-12-15（#64 收口复查：发布原子性回退、`text_of` 契约修复、docs 对齐）

- `doc_convert.convert()` 的发布段抽成 `_publish()`：`shutil.move(staged, tmp)`（tmp 在语料目录内）
  + 同目录 `os.replace(tmp, dst)`。上一版直接 `shutil.move(staged, dst)`，跨盘（系统 temp 在 C:、
  语料在 D:）会退化成非原子复制，崩在中途留半截 dst；失败记 `publish_failed:<ex>`，残留 tmp 仍由
  `_cleanup_tmp` 收。
- `extract.text_of()` 的 md/txt 分支改 `except (OSError, UnsafePath)`：`textio.read_text(root=)`
  在被拒（链接/越界）时抛的是 `UnsafePath`（ValueError 子类），原来会冒到调用方，破坏"失败返回 None"。
- `paths.copy_verified()`：源与目标同一文件时拒绝（先以 `wb` 打开会截断源再读到空文件）。
- `paths._kernel32()`：`WinDLL("kernel32")` 与 `GetFinalPathNameByHandleW` 原型改模块级惰性缓存
  （批量哈希 1500+ 文件时每次重建纯浪费）。
- 文档：`docs/33` 路径边界条目补全原语与两个用例文件；`docs/63` §12.5 加注现为 14 例、§14.2 改
  `_publish()` 描述；`docs/68` §2.2 记 410 行并给导出快照表加"快照不回填"注。
- 用例：`test_handoff_staging` +3（`text_of` 被拒落 None、`_publish` 原子落地、发布失败报错不抛）、
  `test_no_follow_handles` +1（源=目标拒绝且不截断），行数快照 paths 388→410。

## 2026-12-15（#64 收口：句柄真实路径判根内、交接改私有副本、读取点全部接线）

- `paths.handle_path(fh)`：向内核要已打开句柄的真实路径（Win `GetFinalPathNameByHandleW`、
  Linux `/proc/self/fd`、macOS `F_GETPATH`）。`open_verified(root=)` 多一道"句柄真实路径判根内"——
  祖先目录被换成 junction/映射盘时，按已打开的对象就能判出越界，不再只靠"按路径再解析一遍"。
- 交接外部库/进程一律给**私有副本**：新增 `ocr_pages.staged_pdf()`（取页数/渲染/完整性校验都在副本上，
  "源件期间被改"改为比对语料原件）；`convert_one.pdf_to_md`、`question_freq.text_of_pdf/text_of_doc`、
  `bookmarks`、`ocr_merge`、`backfill_convert` 接线；`shutil.copy2/copyfile` → `paths.copy_verified()`；
  `doc_convert.convert()` 让 Word 打开副本、SaveAs 到临时目录、校验通过才落进语料。
- 读取点补根：`docx_safety.read_docx_member(root=)`（ZIP 从校验句柄读）、`convert_one.docx_to_md/
  txt_to_text`、`question_freq.text_of_docx/_docx_numbering`、`extract.text_of(root=)`、
  `chunk_diag.resolve_md`（返回 base）、`chunk_regress`（`textio.read_bytes(root=`）、`reconvert.sha16`、
  `scripts/make_cut1000_samples.py`。
- 行数快照：`kb/paths.py` 388（`tests/test_external_review.py` 与 `docs/68` §2.2 同步）。
- 用例：`tests/test_handoff_staging.py` ×5、`tests/test_no_follow_handles.py` 新增 4 例。

## 2026-12-15（#25 audit 遗漏源撤销陈旧 pass；#7 运行时依赖哈希锁进 CI）

- `gate --audit`：写完台账立刻算"`doc_hash` 非空但不在本轮 covered 集"的行（= 曾判过、这轮
  `convert_log` 里没了），默认把其中 `pass` 的降成 `review`，同步 `source_documents.gate_result`
  并给 `note` 追加 ` [audit-missing]`；不动 `md_path/md_hash`。`summary` 新增
  `uncovered_audit_rows`/`revoked_stale_passes`，有遗漏时重写报告并 warn。
  `--no-revoke-missing` 只看不撤，`--strict-missing` 有遗漏非 0 退出（CI 用）。
  生产库核对"pass 但不在 ok 集"= 0 条（零影响，前瞻用）。
- `scripts/gen_runtime_lock.py` + `requirements.runtime.lock.txt`：只锁运行时依赖（不含 `[dev]`），
  每行带 PyPI 该版本全部分发文件的 sha256（39 包 / 790 条），`--check` 离线比对。
  `ci.yml` 两个作业与 `bge-integration.yml` 改 `--require-hashes` 安装，CI 加 `--check` 步骤。
- 用例：`tests/test_audit_missing_sources.py` ×4、`tests/test_runtime_lock.py` ×3。
- `privacy_scan`：新增 `HASH_PIN` 剥除（`--hash=<algo>:<hex>` / `sha256:<hex>` 等），修掉锁文件里
  十六进制串被 `cn_mobile` 当手机号的误报；裸十六进制仍按原规则扫。`privacy_scan.py` 261 行
  （`docs/68` §2.2 行数表同步）。

## 2026-12-15（#64 残余②：外部库交接改私有副本；T20 第二批金标清单导出）

- `kb/paths.staged_copy()`：`open_verified` 读一次 → 写进 `mkdtemp` 私有目录 → 外部库打开**副本**。
  `pymupdf` 只吃路径、句柄拿不到，"复核到打开"的窗口只能这么关；原路径被换件不影响副本
  （用例里把原文件写坏后副本内容不变）。`gate.pix_fp` 已接线，`gate_file_ledger` /
  `_write_md_dir_ledger` 补 `root=`。代价是一次全量拷贝，只用在交接点。
- T20：`--golden-export 200` 导出第二批待标清单（`build/golden_todo_batch2.json`，
  199 条 / 130 层 / 49 主题 / 盲标 40），金标 177/500，还差 323。填 `topic_gold` 后
  `--golden-load` 回灌再 `--eval`。
- 残余（记台账 T44）：祖先级 relative-open、OCR 子进程与 `shutil.copy*` 的静态复核窗口、
  其余未接线读取点。

## 2026-12-15（#64 主体第一步：句柄级 no-follow 原语）

- `kb/paths.open_no_follow()`：POSIX `os.open(O_NOFOLLOW)`；Windows `CreateFileW(FILE_FLAG_OPEN_REPARSE_POINT)`
  + `GetFileInformationByHandleEx(FileAttributeTagInfo)`——reparse 位一置位就关句柄抛 `UnsafePath`，
  不再顺着链接去读目标。
- `open_verified()` 给了 `root` 时默认 no-follow（清单路径），无 root 保持旧语义；新增 `no_follow=` 显式开关。
  `kb/textio` 的 `read_bytes/read_text_info/read_text` 增 `root=`，`decode_bytes` 仍是唯一解码顺序。
- 接线：`gate` 的题池与 `scan_dir` 读 md 传根、`extract.text_of` 对 `QUESTION_MD_DIR` 下的路径传根。
- 回归 `tests/test_no_follow_handles.py` ×7（含 junction 祖先由 root 复核拦下、无 root 旧语义不变）。
- **残余**（记台账 T44）：祖先级逐层 relative-open、外部进程/库交接的静态复核窗口、其余未接线的读取点。
- 顺带：`docs/68` §2.2 六文件行数表更新到现值（paths 268 / hashing 110），外发时快照在表注里留痕。

## 2026-12-15（T44 第八轮：模型 artifact 身份 + 4 条复核关闭；T27 收口）

- **#61 模型 artifact 身份**：`embed_questions` 钉住 HF revision + ONNX sha256，新增 `--verify-model`
  （缓存缺失/被换件都非 0 退出）；BGE 夜间缓存键带 revision，跑测试前先 `--check` 再 `--verify-model`。
  用例 `tests/test_embed_model_manifest.py` ×5。
- **#7 CI 缓存来源绑定**：`ci.yml` Linux 作业补 `cache-dependency-path`；`--require-hashes` 未做
  （锁文件没有 sha256，需先改 `gen_requirements_lock.py`）。
- **#62 孤儿标签**：`024` + `--mark-orphan-facts` 已覆盖，生产库预览 `to_mark=0 / to_clear=0`；
  运行口径（relabel/重切后补跑）写进 `docs/63` §12.3。
- **复核关闭 4 条**：`#47`（产物只有 JSON/CSV，无 md/html 渲染路径）、`#70`（qcheck 已按 doc_hash 绑定）、
  `#71`（全仓无 `\d+\.` 题号正则）、`#73`（只剩 gate 的 basename 索引，不参与退役）。见 `docs/63` §12.4。
- **T27 收口**：45 篇 `missed>0` 已抽检（噪声率 97%、4 处真漏来自 OCR 差的 PDF 书），37 篇书籍体
  归 gate 侧（T79 已完成），"提高聚类召回"判有意不做——故 T27 关闭，不再挂"部分完成"。
- 仍留 T44 两条：`#25` 撤销口径（待定）+ `#64` 主体（句柄级 no-follow 全仓改造）。

## 2026-12-15（遗留收尾：facts 对账、T107 口径复核、backups 清理）

- **`label_facts` 对账闭合**：`resync 508` = 两轮候选取并集（round1 266 ∪ round2 474，
  两轮候选 hash 重叠 235、其中被改写的重叠 232）；`model 10,603`，合计 11,111 行；
  另查出 **34 条孤儿 facts**（hash 在 `questions` 里无对应行），不参与 extract 重挂，只在统计里出现。
- **T107 复核后关闭**：16 条 `topic_gold=HR与求职` 的金标里一大半本身就是面试过程叙述
  （「扣简历的项目，扣的很细」「没有让我自我介绍，直接就开始了」「面试形式：一对一」…），
  说明金标口径 = 求职动机 + 面试记叙都算 HR。按 T107 原修法剔掉这些行，会把 4 条金标一致的样本改错、
  HR 金标从 0.750 掉回约 0.5，故**不改代码**；提质方向改记到 T20（给金标加"叙述/非题干"维度）。
- **`backups/` 清理**：`kb-20261211-154855-711900.db` 那个被误建成目录的条目（内含一个 121MB 库）
  已移入回收站；同日 5 个 131MB 备份与两对孤儿 `.db-shm/.db-wal` 保留未动。
- 校验：1,739 passed / 0 failed、ruff 干净、`privacy_scan` 0 命中、`doc_audit` 72 份、
  `consistency_check` **40 项**通过（新增"台账无【未做】条目""T107 口径复核有结论"）。

## 2026-12-15（三件收口：冲突组归一 A+C+E、T96 门槛定稿、一致性脚本入库）

- **同 hash 分叉组归一（`docs/68` §9.9）**：A 预测取最小 qid 行（T95 已在）；C 门禁口径**不变**
  （全样本 175），另出 `detail.topic_acc_sensitivity` = 剔掉 36 条分叉组后 `n 139 / 0.8345`，
  只作敏感性——剔样本换读数会把 FAIL 洗成 PASS；E `batch_label._dedup_by_hash()` 让同 hash 的拷贝
  只送一次 LLM、结果复制给其余拷贝（`token=0` + `hash_copy_of`），输出新增 `labeled_unique` /
  `hash_dedup`。存量 674 组不做事后改写：下一次 relabel 自然收敛。
- **T96 门槛定稿**：`HR与求职` 验收由"≥0.8"改为"**≥0.75 且不再下滑**"（当前 0.750），
  理由写进台账 T96——残余 4 条是无求职词的叙述碎片，继续扩词只能对 16 条调参集拟合。
  G6b 的硬门仍是 0.80，未动。
- **一致性核对脚本入库**：`mianjing_kb/consistency_check.py`，`python -m mianjing_kb.consistency_check`
  核"文档读数/台账状态 vs 库内实况与代码事实"，`--docs-only` 不读库（21 项，可进 CI）。
  与 `doc_audit` 分工：后者管结构/引用/迁移区间/命令表，前者管数字与状态。
  用例 `tests/test_consistency_check.py`（含"脚本不许写死本机绝对路径"）。
- 校验：全量 **1,739 passed / 0 failed**、`ruff` 干净、`privacy_scan` 0 命中、
  `doc_audit` 72 份通过、`consistency_check` 39 项通过。

## 2026-12-15（T96 第二轮扩词重跑 + T98–T112 十一条修复）

- **T96 扩词重跑**：候选从 270 扩到 852（非 HR 行 + 39 个求职语境词），relabel 选中 812 / 成功 790
  （`LLM_THINKING=disabled` 才跑得动——GLM-5.3-Flash 关思考前 15 分钟只能出 20 条且大量
  `finish_reason=length`）；`--merge` 被 `pending_review=29`（全 `position_invalid`）拦一次，终审后合入 809 行；
  只保 topic（其余列按合并前备份回退）+ `--facts-sync`。读数 `topic_acc 0.8171 → 0.8286`、
  `family 0.8457 → 0.8629`、金标 `HR与求职` **8/16 → 12/16（0.750）**、`hash_conflict 37 → 36`。
- **外发审阅 13 条 confirmed 全修**（T98/T99/T101/T102/T103/T105/T106/T109/T110/T111/T112）：
  - `llm_client`：`redact` 补云/OAuth 凭据参数名 + 参数名 3 层解码 + "值形状"兜底（T98）；
    新增 `cfg_is_local()` 作费用守卫与 `chat()` 的唯一判据（T99）；`_short_location` 剥 query/fragment
    并截断（T109）；`num_ctx` 透传判 `not remote`（T110）。
  - `paths`/`hashing`：`_check_rel` 拦 Windows 保留设备名与结尾点/空格（T101）；
    `sha256_file/_sized/doc_hash` 增 `root=`，`gate`/`extract`/`purge_origin` 传根（T102）。
  - `wlock`：`lock_dir` 建前逐级查链接、建后用 `resolve()` 复核（T103）；进程内锁换 `RLock` + 线程级
    重入计数（T105）；锁名限 `[A-Za-z0-9][A-Za-z0-9._-]*`（T106）。
  - `privacy_scan`：三处 `git` 子进程显式传 `env`，剔 `GIT_DIR` 类变量、保 `GIT_INDEX_FILE`（T111）；
    工作区分支不跟随符号链接（T112）。
- **连带修复**：`db.backup_db` 保留策略只清文件——`backups/` 里一个被误建成目录的同名条目会让
  `unlink` 抛 `PermissionError`，把 `--merge` 整条带崩（本次实测踩到）。`--review-resolve` 对
  `topic_out_of_vocab` 的行用 `drop` 而不是 `keep`，避免把词表外的主题写进库。
- **用例**：`test_ext_review_findings.py` 去掉全部 `xfail`（12 例，含新增 T102/T109–T112）；6 个靠
  "自己占锁再调一次"模拟互斥的旧用例改走 `held_lock`（另一线程持锁）夹具；涉及行数快照的
  `test_external_review` 与 `docs/68` §2.2 同步。全量 **1,728 passed / 0 failed**。
- 文档：`docs/68` 新增 §9.8（第二轮实跑与残余 4 条）与 §8.8（Max 交叉），`docs/29` §0.2 读数换到
  0.8286，台账 T96 改【已完成】、T98–T112 十一条改【已完成】并新增「第二批修复落地」表，
  README 两行状态同步。

## 2026-12-15（外发审阅补第二家模型：SCNet-Max 交叉 + T109–T112）

- `scripts/external_review.py`：`MODELS` 增 `"max"` 槽（`EXT_REVIEW_MAX_KEY/_BASE/_MODEL`）。DS
  （`DeepSeek-V4.1-Flash-1017`）实测 HTTP 402 `Insufficient Balance`，本轮缺席，第二家用 SCNet-Max。
- 交叉实跑：4 单元 × 1 模型 = 4 次调用、22 条候选、schema 0 错、~102s、in 24.8k / out 14.6k token。
  `--merge` 后 35 条（13 GLM + 22 Max），**fingerprint 零重叠**，配对只能人工按语义做。
- 定级结果：T103/T104 被第二家独立确认，T98 命中一半；4 条 Max-only 成立补记
  **T109**（3xx 分支回显 `Location` query）、**T110**（`num_ctx` 门用 `provider` 而非实际端点）、
  **T111**（`privacy_scan` 的 git 子进程继承 `GIT_*`）、**T112**（非 staged 分支跟随符号链接，
  由 needs_validation 升级）；15 条判误报/设计取舍，理由逐条写入报告 §5.3。
- 口径变化：GLM 的 13 条里只有 2 条被第二家背书，其余引用时须标"单模型 + 已复现"；
  两家都漏 T99/T105，说明并集不等于覆盖。
- 文档：新建 `docs/项目审核报告/外发只读审阅-2026-12-15.md` 的 §五（交叉结果），`docs/68` 新增 §8.8
  并改写 §8.7 的 DS 待办（由"key 缺失"改为"余额 402"），台账新增 §十八（T109–T112）。
- `docs/README.md`：`68` 与审阅报告两行同步。

## 2026-12-15（review 收口：CLI 异常出口 + 空选集提示 + `label_facts` 对齐 T108）

- **`--relabel` 缺 `--qids-file` 的出口**：原来抛裸 traceback（exit 1），现在 `main()` 接 `ValueError`
  走 `{"fatal": …}` + `exit 2`，与 `ConfigError` 同口径。
- **空选集不再静默**：指定 `--qids-file` 却没选中任何行时（多半是已打标、需要 `--relabel`），
  `run_batch` 输出增 `qids_requested` / `qids_selected` / `qids_note`；qids 文件解析抽成
  `read_qids_file`，打标与维护两条入口共用同一套校验。
- **T108 修**：新增 `--facts-sync-qids <清单> [--facts-sync-apply]`——按最小 qid 那行（T95 口径）把
  `label_facts` 的 topic/qtype/difficulty/tags 抹到 `questions` 现况，`source` 记 `resync`。
  动因不只是统计偏差：`extract.store()` 会按 facts 把四列重挂回 `questions`，facts 落后时"只取 topic"的
  回退会在任何一次重抽被顶回去。实跑 262/270 个 hash 改写（qtype 66 / difficulty 101 / tags 262），
  重跑幂等；残差 8/13/77 行来自同 hash 多拷贝互相矛盾（归 674 组分叉组的决定）。
- 用例：`test_run_batch_qids_note_explains_empty_selection`、
  `test_facts_sync_aligns_label_facts_to_questions`（dry-run/apply/幂等）。
- 文档：`docs/15` 新增 §3.9（relabel 通道 + 整列覆盖 + facts 对齐 + 已 staged 坏行的唯一出口），
  `docs/33` 的 `batch_label.py`/`label_facts` 两行同步，`docs/68` §9.7 补 T108 修法与残差口径。

## 2026-12-15（T96 存量重跑落地：`--relabel` 通道 + 只取 topic 的合并口径）

- **新增 `batch_label --relabel`**：`pick_targets` 的 `TODO_PREDICATE` 只挑"未打标"的题，prompt 改了
  要重跑存量时已打标的行选不出来（实测 270 条候选只命中 16 条）。`--relabel` 放开该谓词，但必须同
  时给 `--qids-file`，否则 `ValueError`——一句命令行不该触发整库重刷。用例：
  `test_pick_targets_relabel_includes_already_labeled_rows`、
  `test_pick_targets_relabel_requires_explicit_qids`。口径同步进 `docs/15` §3.5。
- **实跑**：270 条候选 → `todo 249 / labeled 247 / failed 2 / skipped_code 5`，159 s / 324,606 token /
  ¥0.2973；staging 累计 263 行。首跑 `--merge` 被 `pending_review=5`（全是 `position_invalid`）拦下，
  `--review-resolve …:keep` 终审后放行。
- **只取 topic**：整列 merge 会让 `difficulty_acc 0.7478 → 0.7304`（GLM 与本库生产标签不同源），
  故把 qtype/difficulty/position/quality/tags/canonical_q 回退到合并前备份，只保留 topic 变更。
  门禁：`topic_acc 0.8114 → 0.8171`（142→143/175）、CI [0.7533, 0.8674]、`qtype/difficulty` 不变、
  `hash_conflict 35 → 37`；金标 `HR与求职` 6/16 → **8/16**。
- **两条新发现的欠账**（记入台账 §十六）：新转 HR 的 64 条里约 1/3 是叙述碎句（T107）；
  `label_facts` 与 `questions` 对同一 hash 的 qtype/difficulty 说法已不一致（T108）。

## 2026-12-15（T100/T104 修复；T96 prompt 收窄措辞）

- **T100**：`probe_provider.post` 按 `is_local_endpoint(url)` 选 opener——回环探测改走 `_OPENER_NOPROXY`，
  与 `llm_client` 的 C4 口径一致（回环走代理 = key 与正文整包进代理）。
- **T104**：`wlock.lock_name_for_target` 改用 `_same_name()`（`os.path.normcase`）比对文件名——
  Windows 上 `面经库.DB` 与 `面经库.db` 是同一文件，原先会派生 `kb`/`online` 两个锁名、互斥失效。
- 两条用例已摘掉 `xfail`；`tests/test_external_review.py` 的六文件行数表随修复同步（284→288、207→214），
  `docs/68` §2.2/§2.6/§8.7 的行数、字符数与 token 估算一并重测（1,703→1,714 行、16,819→16,938 token）。
- **T96 prompt 收窄**：去掉"学习路径"这个过宽触发词，补"问具体技术怎么做（怎样阅读源码/如何实现某功能/
  某 API 怎么用）按技术主题判，不因出现『学习』『了解』字样改判"；用例
  `test_system_prompt_declares_hr_priority_over_tech_words` 增加两条断言。

## 2026-12-15（T96 小批验证：28 条 × 3 组，条款本身有效但证据是 in-sample）

- 方法：不写库、不碰 staging——把 `llm_client.chat` 换成直连实现（关思考），其余全走 `label_one`
  的真实校验链路；同一批 28 条（`HR与求职` 16 + 相邻技术 12）只改 system prompt。
- 读数：`HR与求职` 库内 6/16 → GLM 无条款 9/16 → 有条款 **14/16**；相邻技术 9/12 → 6/12 → 5/12；
  合计 15/28 → 19/28（0.536 → **0.679**）。同一模型去掉条款 HR 掉 5 条、技术只差 1 条。
- 技术侧"退步"多为粒度/视角差异（`Java基础→并发编程`、`计算机网络→网络安全`）；真错判只有
  「如何阅读源码」被判 `HR与求职`（条款里"学习路径"过宽）。收窄措辞后总分持平、差异仅 2 条。
- 限制写进 `docs/68` §9.6：in-sample、只走严格同名口径、生产标签来自另一模型（只有
  `无条款 → 有条款` 是干净 A/B）。结论：值得全量重跑，但不能断言全量会涨。

## 2026-12-15（外发审阅定级：13 条候选 → 9 confirmed，新增报告与复现用例）

- 新建 `docs/项目审核报告/外发只读审阅-2026-12-15.md`（一次性报告），并对 13 条候选逐条复现：
  **9 confirmed / 2 needs_validation / 2 rejected**。证伪两条：`secret` 规则漏检 JSON 键值（实测命中）、
  `ensure_no_link` 跳过叶级悬空链接（`resolves_inside(root)` 已先拦，11 个调用点都传 root）。
- confirmed 8 条的断言钉在 `tests/test_ext_review_findings.py`（`xfail(strict=False)`，修好自动 `xpass`）；
  T102（`open_verified` 从不带 root）用命令复现。
- 台账新增 §十六 T98–T106，全部【未做】；`docs/README.md` 索引同步。
- 影响面最大的是 T100（回环探测走代理，与 2026-12-10 C4 的加固结论不一致）与 T104（锁名大小写敏感，
  同一在线库两种写法互斥失效，与 T88 同类）。

## 2026-12-15（外发审阅真发跑通：思考型模型两个可选参数）

- `scripts/external_review.py` 新增 `EXT_REVIEW_NO_THINKING=1`（请求体带 `thinking: {type: disabled}`）与
  `EXT_REVIEW_TIMEOUT_S`（单次超时，默认 180）。原因是 GLM-5.3-Flash 属思考型：`max_tokens` 小时
  `content` 为空、`reasoning_content` 吃满预算；不加限制时单个单元会跑过 180s 超时。两个参数都只在
  显式开启时发，服务端不支持就 400，不静默降级；返回记录里带 `request_options` 便于事后对账。
- 实跑（GLM 单模型）：4 单元 4 次调用、13 条候选、schema 0 错，耗时 80s/102s/170s/79s。
- 快速筛查：`secret` 规则对 `{"api_key": "sk-…"}` 命中 → "JSON 键值漏检"证伪；`write_lock` 的 `name`
  直接拼 `f"{name}.lock"` → 锁名拼路径成立；`threading.Lock` 非 `RLock` → 同线程重入自锁成立；
  `_check_rel` 不拦 Windows 保留设备名/结尾点空格 → 成立但低危。其余 9 条待复现。
- 新增用例 `test_send_no_thinking_option_is_opt_in`；`tests/test_external_review.py` 32 passed。

## 2026-12-15（T94 落地：孤儿金标可见 + 超阈值 WARN）

- 新增 `verify_ledger._golden_orphan_hashes`：金标 hash 与 `questions` ∪ `labels_staging` 求差，
  400 个一批避开 SQLite 变量上限。`--eval` 的 `detail` 增 `golden_orphan` / `golden_orphan_hashes` /
  `golden_orphan_ratio` / `golden_orphan_note`，样本不足的 WARN 分支一并带出。
- 判定语义不变：孤儿不进分母、不判对错；**占比 >5% 且 ≥5 条**时状态由 PASS 降 **WARN**
  （不 FAIL——已判样本的对错没变，孤儿只说明金标池在跟库脱钩）。
- 实测 `golden_orphan=2`（1.13%），未触发 WARN，`topic_acc 0.8114` 不变。
- 新增用例 `test_g6b_counts_golden_orphan_and_warns_over_ratio`。

## 2026-12-15（T95 落地：同 hash 取行口径钉死 + 矛盾组进报告）

- **取行口径统一为最小 qid**：`golden_load` 取题（原 `LIMIT 1`）、`g6b_golden` 的 staging/questions
  两侧 join、`--to-csv` 的参照列全部显式 `ORDER BY qid`——`LIMIT 1` 的返回值依赖查询计划，
  换个索引就可能给出另一个预测，金标会"时对时错"。
- **矛盾组进报告**：新增 `verify_ledger._hashes_with_conflicting_labels`，`--eval` 的 `detail` 增
  `hash_conflict` / `hash_conflict_qids` / `hash_conflict_note`，`--golden-load` 返回增
  `hash_conflict` / `hash_conflict_qids`（同时给 `qid` 便于定位）。门禁**不因矛盾组改判**——
  把不确定样本剔出分母只会换好看读数。
- **实测**：`hash_conflict = 35`（177 条金标落在 674 组分叉组里）；读数**零变化**
  （`topic_acc 0.8114`、`qtype/difficulty 0.7478`），说明现状 `LIMIT 1` 本就等价于最小 `rowid`，
  这次买到的是确定性与可见性。
- 未做：按 `canonical_questions` 簇代表行取值（该表无 `qid`/`q_norm_hash` 回指，需先补映射）；
  674 组分叉本身未合并（打标/切题侧问题）。
- 新增用例 `test_g6b_reports_hash_conflict_and_uses_min_qid`、`test_golden_load_picks_min_qid_row_and_reports_conflict`；
  `pytest` 1,708 passed / 6 xfailed。

## 2026-12-15（代码↔文档一致性复核：docs/29 基线更新、枚举用例、陈旧读数清理）

- **`docs/29` 新增 §0.2 "2026-12-15 金标回灌后的基线"**：177 条金标（agree 80 / disagree 15 / gold 82）、
  `matched 175`、`topic_acc 0.8114` / CI [0.7470, 0.8625]、`qtype/difficulty 0.7478`、
  盲标 0.4545 / `acc_corrected 0.6010`、`schema_version` 顶到 027、`golden_labels_history` 5 行。
  §0 表的 `golden_labels` 行加"已增至 177"指引；§0.1 保留为回灌前时点快照并标注不要混用。
- **清掉 4 处陈旧读数/状态**：`docs/68` §1.1（现状表标注时点 + 指向 §0.2）、§8.6 第 3 行
  `topic_acc` 改 0.8114；`docs/README` 的 `docs/68` 状态行从"剩余只有人工标注→回灌→--eval"
  改为已闭环 + 剩余项；§一 清单字段与 §8.1 `golden_load` 行补 `keep` 与"比既有 gold"语义。
- **新增用例 `test_verdict_enum_matches_batch_label`**：钉住 `scripts/golden_todo_csv.py` 的
  `VERDICTS` 与 `batch_label.GOLDEN_VERDICTS` 同值（T92 的 qtype 就是两侧各写一份枚举漂掉的）。
- 校验：24 项一致性核对（迁移数/枚举/库列/读数/区间/history 行数/代码行为/prompt 条款/无残留旧读数）
  全通过；`pytest` 1,706 passed / 6 xfailed；`doc_audit` 72 份通过；`privacy_scan` 0 命中；`ruff` 绿。

## 2026-12-15（T96：关键词兜底被证伪，打标 prompt 补求职类优先级）

- **`build_system_prompt` 补 topic 优先级条款**：题干主体是求职动机/面试过程/岗位理解/个人特质时
  一律 `HR与求职`，`C++`/`DBA`/`测试开发`/`产品经理` 这类词只是修饰语。原 prompt 只给了
  "HR/求职→HR与求职"的词表映射，没给"压过技术实体"的优先级，`为什么选择测试开发` 于是被判 `软件测试`。
  用例 `test_system_prompt_declares_hr_priority_over_tech_words` 钉住该条款（无词表时不注入）。
- **关键词兜底方案被数据否决**（`docs/68` §9.6）：全量 7 组正则捞回 12/16 HR 金标，但全库翻动 234 条、
  误伤约 80%（「面试官：如何保证顺序性」这类面经叙述、`为什么选择 Netty`、`Spring Boot 有哪些优点`
  全被误捞）；保守子集捞回 8/16、翻动 18 条、误伤约 6%，只能当临时补丁。根因：`topic_rules.yaml`
  的规则只作用在文件名/目录名，对题干无效。
- **未做**：存量标签需重跑才会变（要 LLM 预算，且会连带改动其他主题预测）；建议先 20–30 条小批验证。
- **存档**：`build/golden_todo.csv`（120 行空白导出，0 条已填）改名为
  `golden_todo.prev120-20261215.csv`，沿用 `*.prev…` 留档约定，未建副本。

## 2026-12-15（T97 落地：维度级金标改判通道 + 迁移 027）

- **迁移 `027_golden_label_dim_verdicts`**：`golden_labels` 与 `golden_labels_history` 各加
  `topic_verdict` / `qtype_verdict` / `difficulty_verdict`（存量 NULL=未记录，读侧退回行级 `verdict`）。
- **`golden_load` 改造**：① `disagree` 的比对对象从"库内预测"改为**既有 gold**（无既有行才比预测）
  ——库重跑后预测改好了，仍能把落后于库的错 gold 改回来，原实现会以"与当前预测相同"拒绝；
  ② 新增 `keep`：覆盖时保留该维既有 gold，只改一维而不顺手把另外两维按当前预测重写；
  ③ 行级 `verdict` 改为三维汇总（任一维 `disagree` → `disagree`），锚定偏差的 agree 率
  不再把"改了 qtype 的行"算作完全同意；④ 覆盖守卫从"新行 verdict=agree 就拒"改为
  "三维全 `agree` 才拒"。CSV 通道（`scripts/golden_todo_csv.py`）同步接受 `keep`。
- **修数**：按 `g` 的判读改回 6 格（`210319`/`204424`/`199869` 的 qtype、`199869` 的 difficulty、
  `217260` 的 qtype、`217649` 的 topic），`loaded 5 / overwritten 5 / dim_disagree {topic 1, qtype 4, difficulty 1}`，
  旧行连同原 gold 与 reason 进 `golden_labels_history`。
- **读数**（`--eval`，门禁仍 PASS）：`topic_acc 0.8171 → 0.8114`（142/175，CI [0.7470, 0.8625]）、
  `qtype 0.7826 → 0.7478`、`difficulty 0.7565 → 0.7478`、`acc_corrected 0.5839 → 0.6010`。
  修前的偏低不是偏高：那 6 格 gold 停在旧快照上，一直被记成错误。
- 新增 4 条用例（只改一维、按既有 gold 改判、`keep` 需既有行、三维全 agree 不可覆盖）；
  全量 `pytest tests` 1,704 passed / 6 xfailed；`docs/33` 迁移区间 `001–027`。

## 2026-12-15（金标落库后复核：登记 T97 改判通道缺口）

- **文档补全**：`docs/68` §9.3 由三项扩为四项、新增 ④；台账十五节由 T92–T96 扩为 T92–T97。
- **新登记 T97（未做）**：落库后逐格对账发现 6 格 agree"静默改指"（`g` 判一致、但该维度库内值已
  漂移，`agree` 落的是新值），其中 4 格与 `g` 原意相反，使 `qtype_acc` 虚高约 2.6 点、
  `difficulty_acc` 虚高约 0.9 点；根因之外的硬伤是 `golden_labels.verdict` 为行级（由 topic 决定），
  `--golden-overwrite` 拒绝"新行 verdict=agree"，**只错 qtype/difficulty 的行无改判通道**。
  建议维度级 verdict 或覆盖判定改看"任一维 disagree"。
- **口径说明**：`其他` 的 `acc_exact 0.2` 主要来自切题残句的归属约定，与 `HR与求职` 的真错判
  不同源，两者不宜合并解读。
- 仅文档变更，未动代码与库内金标。

## 2026-12-14（金标标注通道：qtype 枚举对齐 + 回归用例）

- **修 `scripts/golden_todo_csv.py` 的 `QTYPES`**：原值 `八股/场景/项目/手撕` 与
  `batch_label.QTYPES`（`八股/算法/HR/场景/项目`）不同值——`--to-json` 把合法的 `算法`/`HR`
  判非法（120 条金标标注里 6 条 qtype gold 被这一关拦下），同时放行语料中不存在的 `手撕`。
- **新增用例** `tests/test_golden_todo_csv.py::test_qtype_enum_matches_batch_label`：断言两侧同值、
  `算法`/`HR` 往返通过、`手撕` 被拒。只改常量不加断言，下一次增删枚举仍会静默漂移。
- 验证：`pytest tests/test_golden_todo_csv.py` 8 passed、`ruff check` 干净、真实清单 `--to-json` 120/120。
- 同轮记录项进 `docs/68` §九 与台账 **T92–T94**（T93：表格 `current_*` 快照与 `agree` 取库内值
  语义不一致，待拍板；T94：既有金标 2 条 hash 失配无告警）。

## 2026-12-14（金标参照列改取库内值：T93 选 A 落地）

- **`scripts/golden_todo_csv.py`**：`--to-csv` / `--to-csv --split` 的 `current_*` 参照列改为按库内
  当前标签填（默认 `$KB_BUILD_DIR/kb.sqlite`，`--db` 可指定；显式路径不存在直接退出 2，不静默退回）。
  找不到库时退回清单快照，并在结果里写明 `current_source` / `note`。漂移不吞：输出 `drift` /
  `drift_qids` / `db_missing`，供回灌报告留证。
- **取值口径与 `golden_load` 对齐**：`load_current` 走 `rowid IN (SELECT min(rowid) … GROUP BY
  q_norm_hash)`，等价于 load 的 `WHERE q_norm_hash=? LIMIT 1`——参照列若取错行，会出现"表格里
  看着对、回灌却判错"。
- **新增输出 `dup_hash_groups` / `conflict_hash_groups` / `conflict_hashes`**：生产库 21,436 行
  只有 12,162 个 `q_norm_hash`（5,199 组重复，674 组组内标签互相矛盾），一句话的"库内当前标签"
  不唯一，登记为台账 **T95**（未做：`golden_load` / `g6b_golden` 应改用规范行并单列分叉告警）。
- **新增用例 4 条**：库内值优先 + 漂移计数 + 默认库解析 + 无库退回、盲标行仍留空、`--db` 生效与
  不存在的库退出 2、同 hash 多行时跟随 `LIMIT 1` 并报分叉。`tests/test_golden_todo_csv.py` 12 passed。

## 2026-12-14（外发只读审阅通道：方案定稿 + 代码落地，dry-run 通过）

- **新增 `scripts/external_review.py`**（外发只读审阅通道，独立于 `llm_client`）：`--dry-run`（只打包+脱敏，
  不联网）/ `--send --model ds|glm [--unit]`（真发）/ `--merge`（两模型候选并集去重）/
  `--validate`（本地 schema）/ `--report-check`（报告提交前自检）/ `--out-dir`。
  - **4 个审阅单元**（`privacy_scan` / `paths`+`hashing` / `llm_client`+`probe_provider` / `wlock`），
    依赖模块以只读上下文随主模块发、不单独审计；`wlock` 因与三个主模块无依赖关系升为独立单元。
  - **传输护栏**：只允许 https、**禁代理**（空 `ProxyHandler` + 守卫）、**禁重定向**（3xx 直接失败）、
    超时 180s 不重试、响应封顶 4MB、错误体封顶 500 字节并脱敏；key 只进请求头，不入返回值/异常/落盘。
  - **脱敏**：本机根路径 → `<REPO>`/`<HOME>`/`<BUILD>`，再套 `privacy_scan.RULES`（单一事实来源）+
    两条保守补充规则（`Bearer <token>`、`*_KEY/_TOKEN/_SECRET="<字面量>"`）；**不设豁免**，命中数写进 manifest，
    命中 >0 的单元在 prompt 末尾附 `MASK_NOTE`（说明占位符是发送方遮蔽的示例，不是代码缺陷）。
  - **授权闸是本工具自己的** `EXT_REVIEW_ALLOW_UPLOAD=1`（不复用被审模块 `llm_client` 的
    `LLM_ALLOW_CONTENT_UPLOAD`）；每模型 `EXT_REVIEW_DS_/GLM_KEY/_BASE/_MODEL`，端点不硬编码、不落盘。
- **新增 `tests/test_external_review.py`**（31 例）：单元划分与真实 import 关系、六文件行数表、脱敏、
  不设豁免 + `MASK_NOTE`、prompt 约束、本地 schema（拒 `severity`/`confirmed`/错 verdict/未知 module）、
  JSON 数组抽取容错、归并去重与保留单模型命中、报告自检与 `external-review: allow-url` 逃生口、
  传输护栏（key 不入日志/落盘、外发闸未放行不发）、dry-run 不联网。
- **dry-run 实测**：6 文件 / 1,703 行 / 62,994 字符 / **16,819 token 每模型**（8 次调用 ≈ 33.6k 输入 token，
  约为原估 30 万的 1/9）；脱敏命中 9 处，全部是 `privacy_scan.py` 自身的规则示例。
- **方案修正（`docs/68` §二 / §2.8 / §8.7）**：① 依赖方向写反（`open_verified` 定义在 `paths.py`，
  `hashing` 是消费方）；② 授权闸不应复用被审模块的闸；③ `validate-findings.cjs`/`report-schema.json`/
  `security-audit` 在本仓库不存在 → 改为脚本自带 schema；④ 成本按单元化重估；⑤ 行数表复核无误
  （先前 1,466 是 PowerShell 计数口径差异，非文档漂移）。台账 T44 补注。
- **未真发**：DS v4-flash / GLM flash 的 key 与端点未提供；产物只在 `build/external_review/`（gitignored），
  未写台账、未改仓库其他文件。校验：`pytest tests/test_external_review.py` 31 passed、`ruff check` 全绿、
  `privacy_scan --staged` 0 命中。

## 2026-12-14（T20 生产侧执行 + 配额分配修正）

- **生产库 apply 025 + 026**：生产原为 `024_label_facts_orphaned`，持 `kb` 写锁（等 `kb refresh --reembed` 释放）
  后 `db.connect` 一次性 apply；`schema_version` 26 条、`PRAGMA integrity_check = ok`、`golden_labels` 60 行不变，
  新列回填 `staging_sample`/`gold`/`0`（60/60）、`annotator`/`created_at` 原值保留、`updated_at` 全 NULL。
- **旧 500 条清单改名留档**：`golden_todo.json`/`.csv` → `*.prev500-20261214.*`、`golden_batches\` →
  `golden_batches.prev500-20261214\`（内容未动、0 条已填；旧清单 10 条 `current.topic`、41 条 `qtype`、
  15 条 `difficulty` 已与当前库漂移，走 `agree` 通道会把失效预测写成金标）。
- **`_allocate_weighted` 修正（重要）**：原实现是"多轮按比例再补"，比例份额 <1 的长尾主题一轮也轮不到，
  余量被反复倒给最大的主题——实测 120 条下 `Java基础` 拿 12 条（最大余数法是 7 条），合并 180 条后
  n≥5 主题仅 9 个，与 `docs/68` §6.3⑦ 分配表和 §7.0 验收（n≥5 主题 12 个 / `Java基础` 9 / `其他` 9）全部对不上。
  改为**单轮最大余数法**（`floor(理想份额)` + 小数部分从大到小逐条补，受各主题剩余容量封顶；`n` 比保底总和
  还小时仍放弃保底）。新增 `test_allocate_weighted_uses_single_pass_largest_remainder`。
- **重导 120 条并生成标注入口**：`--golden-export 120 --weighted` → `sampled=120`、`blind=24`、
  与既有 60 条金标零重叠、hash 唯一；`golden_todo.csv`（120 行 × 14 列，gold/verdict 全空不预填，
  盲标行 `current_*` 为空）+ `golden_batches\golden_todo-01.csv`(100) / `-02.csv`(20)。
  合并 180 条后 n≥5 主题 12 个、n≥8 主题 2 个（`Java基础` 9、`其他` 9），与 §7.0 逐项吻合。
  第一次导出的清单改名为 `golden_todo.weighted-iter-20261214.json` 留档。
- 文档：`docs/68` §8.4–§8.6、`docs/29` §0.1、台账 T20、`docs/README`。

## 2026-12-14（T20 金标口径落地：总数 180 + 三态 + 覆盖口径 C）

- **迁移 `026_golden_labels_provenance`**：`golden_labels` 增 `sample_source`（存量回填 `staging_sample`）/
  `verdict`（回填 `gold`）/ `blind`（回填 0）/ `updated_at`（可空），新建 `golden_labels_history` + `idx_glh_hash`。
  `meta/schema/008_golden_labels.sql` 不动，由 `db.MIGRATIONS` 管理。**本轮只在临时库验证，未应用到生产库**。
- **`golden_export` 加权抽样 + 盲标**：默认每主题保底 2 条 + 余量按去重题量比例分配、主题内按 qtype 轮转
  （`_allocate_weighted`）；`--no-weighted` 保留旧的 `(topic,qtype)` 均等轮转，历史清单可复现。
  `--blind-ratio`（默认 0.2）用 seeded RNG 标盲，盲标行 `current=null`（标注时不能看到模型预测）。
- **`golden_load` 三态 + 覆盖口径 C**：`topic/qtype/difficulty_verdict` 取 `agree`/`disagree`/`skip`；
  `agree` 取**库内当前** topic（不是清单快照，实测旧清单有 10 条已漂移）、`disagree` 必须给封闭词表内
  且与当前预测不同的 gold、`skip` 不入库不进分母且全批超 `max(1, 10%)` 整批拒绝；盲标行禁止 `agree`。
  覆盖改为**默认拒绝**（原 `INSERT OR REPLACE` 会让 `agree` 通道自动改写人工金标）：`--golden-overwrite`
  必须配 `--golden-reason`，冲突行含 `agree` 一律拒绝，旧行整行进 `golden_labels_history`，
  `created_at` 保持首次值、改动时间进 `updated_at`。无 verdict 的旧清单仍走"gold 必填"原口径。
- **`g6b_golden` 判定源与双口径**：判定源从"staging 有交集就用 staging"改为 `staging ∪ questions`
  （按 hash 去重、同 hash 优先 staging；questions 侧只纳入 `topic` 非空行）——旧口径下批次里**碰巧命中 1 条
  金标题**就会让 n 从全量塌到个位数 → WARN → 门禁静默失效。detail 增 `n_staging`/`n_questions`/`n_by_source`、
  `topic_acc_upper95`、`provisional`、`weak_topics_strict`@8（仅参考）、`weak_topics_detail`（`n`/`acc_exact`/
  `acc_family`）、`weak_min_n={"base":5,"strict":8}` 与盲标锚定偏差校正（`missed=max(0,a_nb−p_blind)×n_verdict`）。
  **`G6B_MIN_N=50` 与 `topic_acc<0.8 → FAIL` 均未放宽；门禁不因校正新增 FAIL。**
- **`scripts/golden_todo_csv.py`**：`CSV_FIELDS` 增 `blind` + verdict 三列；盲标行不输出 `current_*`；
  `to_json` 回合 verdict、放行 agree/skip 的空 gold、盲标 `agree` 行级报错——三态方案的真实人工入口。
- 用例：新增/改写 9 条（覆盖口径 C 全链路、三态、盲标 agree 与 skip 上限、加权+盲标导出、union 判定源、
  @5/@8 双报与区间、锚定偏差、CSV verdict 往返与盲标隐藏）。全量 `pytest`（忽略 integration）通过、
  `ruff` 全绿、`doc_audit` 72 份通过、`privacy_scan` 0 命中。
- 文档：`docs/15`（G6b 行 + §3.8 口径表）、`docs/29` §0.1（金标基线）、`docs/33`（迁移 026 / 表 / 职责）、
  `docs/62` §4.3（500 条口径作废）、台账 T20、`docs/68` §八（落地记录）。

## 2026-12-14（T27 收口：疑似漏题按形态分桶）

- `chunk_v2` 输出新增 `missed_spans`（疑似漏题的位置明细）。只加输出字段，**不改切题判据、
  不动 coverage 口径**——`missed` 仍按原式参与净覆盖计算。
- `chunk_diag` 新增 `missed_shapes()`：把每篇的疑似漏题按首行形态分四桶
  `heading`（`#` 标题）/ `numbered_q`（`题048`、`第N题`、`Q12`）/ `question_like`（问号收尾或
  疑问/任务词开头）/ `other`，进 `rows[*].missed_shapes` 与 `summary.missed_shapes`。
- 起因：45 篇 0 题文档逐处抽检发现 **125 处疑似漏题里 121 处是噪声**（章节小标题、答案正文、
  文章强调行），只有 4 处真漏且属"OCR 烂书该在 gate 拦"。全量 5,207 处分桶为
  `heading 2,148 / other 3,039 / numbered_q 10 / question_like 10`——真正值得跟的只有 0.4%。
- 用例：`test_missed_shapes_separates_real_misses_from_heading_noise`、
  `test_qset_number_regex_accepts_common_forms`。

## 2026-12-14（T88 锁名统一 + T79/T80 诊断收口）

- **T88 锁名统一**：`wlock.write_lock` 在给了 `target` 时一律用 `lock_name_for_target(target)` 覆盖
  调用方写死的 `"kb"`/`"online"`——锁名只由"目标是哪个库"派生，两套命名不再可能并存
  （原先同一在线库上 `extract` 拿 `kb.lock`、`refresh` 拿 `online.lock`，互不可见）。
  `lock_name_for_target` 同时改成按文件名判定（`面经库.db` → `online`），不再跟 `config.DB_PATH`
  比对（config/环境变量未初始化时比对会漂）。6 个只传 `build_dir` 的调用方补上 `target`。
- **T79 / T80 收口（判据不改，诊断可观测）**：`chunk_diag.suspect_numbered()` 早已把两种形态单列，
  本轮补 `summary.top_suspect`（按可疑行数排前 15 篇，带题数）。生产只读实测 1,455 篇 / 55,475 题：
  T80 形态 1,506 行 / 45 篇、T79 形态 171 行 / 45 篇，合计 46 篇（3.2%）——全部是整本书/手册
  （Java面试宝典、面经手册·小傅哥、LeetCode 101、ZooKeeper 书籍），属"该不该入库"而非"怎么切"，
  与 `深入了解性能优化` 判 PDF 纯文章同型，故改在 gate 侧处理，不动 L3 判据。
- 用例：新增 3 条（`test_lock_name_follows_target_not_call_site_literal`、
  `test_online_database_writers_are_mutually_exclusive`、`top_suspect` 断言）。

## 2026-12-14（T43 方案 A：治理字段快照表 + 延迟重挂）

- **迁移 `025_governed_snapshots`**：新表 `governed_snapshots(doc_hash, q_norm_hash, q_text, qid,
  fields JSON, captured_at, applied_at, applied_qid, applied_how, applied_score)`，
  `UNIQUE(doc_hash,q_norm_hash,q_text)`；部分索引 `idx_gs_pending`（只索引未挂回的行）+ `idx_gs_hash`。
- **`remap_state` 库内快照**：`capture()` 只存有值字段（空值不覆盖新数据）、重捕获清回 `applied_at`；
  `pending()` 出待挂统计；`reattach()` 复用 `plan_doc` + `_merge_into`（精确 hash > 包含 > 相似度，
  只补空、不覆盖新标签），匹配上的写 `applied_how/applied_score`，没匹配上的保持 pending。
  CLI 增 `--pending` / `--reattach [--apply]`，`--snapshot` 由必需改为三选一。
- **`extract --snapshot-state`（显式开关，默认关）**：开启时未匹配且带治理的旧题先落快照表再放行；
  原单条 raise 拆成"`label_facts` 失去最后引用仍阻断"与"未匹配题未全部落快照才阻断"两条。
  `loss` 报告新增 `state_snapshotted` / `state_snapshot_note`（放行路径也带上"该重挂"提示）。
  **不开则行为与改动前逐字一致**，原有 14 条 fail-closed 契约用例零改动通过。
- **踩坑记录**：① `reattach` 初版按列名取 `doc_hash`，CLI/测试连接可能是 tuple，改按下标取；
  ② 端到端首跑 `rows_updated=0`，根因是 `_prepare_rows_preserving_state` 的 `select_cols`
  没读 `q_text`，快照里题干为空导致相似度永远匹配失败——补 `q_text` 并加注释；
  ③ `state_snapshot_note` 原先在 `loss_report.update()` 之后才赋值，放行路径丢提示，补一次显式写入。
- 用例：`tests/test_remap_state.py` 8 条（只存有值字段+幂等、重捕获清 applied、重切后挂回且
  pending 归零、dry-run 不写、未匹配保持 pending、不覆盖新标签、无表时报 error/available=False）、
  `tests/test_extract.py` 2 条（`snapshot_state` 放行并成功重挂、无 025 表时仍 fail-closed）。
- 验证：`ruff` 全绿；`pytest --ignore=tests/integration` 全绿；`doc_audit` 71 份通过
  （`docs/33` 迁移范围改 `001–025`）；`privacy_scan` 369 文件 0 命中；`chunk_regress --fixtures`
  题 24 = 基线 24。另做跨进程 CLI 演练：合成库两题改题干使 hash 全变，`--reattach --apply`
  输出 `matched 2 / rows_updated 2 / by_how {contain: 2}`，`topic`/`tags` 全挂回、`pending` 归 0、生成备份。

## 2026-12-14（评审第十批：T90 切题器/指标性能三小项）

- **T90①** `chunker.main()` 删掉自带的第三份解码顺序，改走 `kb.textio.read_text_info`
  （局部导入，`chunk()` 仍是"仅 stdlib 纯函数"）。解码口径回到只剩一处。
- **T90②** `_local_outline_mask`：`_match_question` 按行号缓存，同一行一趟只判一次
  （原实现最多判 4 遍）；`_run_answer_len` 改接行号数组复用同一缓存。
  先试过的"首现排序 + 单游标"写法实测无收益（0.97~0.99x）已放弃，缓存版 1.25~1.64x，
  94 篇语料的 `chunk_v2` 输出与旧版逐字节相同。
- **T90③** `kb.textmetrics.metrics()`：一次去空白、一遍统计算出 3 项指标（原 5 次去空白 +
  4 遍遍历）；有效字符判定抽成 `_is_valid`，单项函数与合并实现共用同一口径。
- **T90④** "同题去重 ≥3 条时 items 乱序"复核结论：未复现（保位替换不搬移），
  补用例锁顺序后关闭该怀疑。
- 用例：新增 6 条（`test_chunker_cli.py`、`test_chunker_outline_scan.py`、
  `test_textmetrics.py` 三条、`test_chunker_defect_fixes.py` 一条）。
- 验证：`ruff` 全绿、`pytest`（忽略 integration）全绿、`doc_audit` 71 份通过、
  `chunk_regress --fixtures` 题 24 = 基线 24（判据未受扰动）。
- **代码 ↔ 文档一致性核查**（`docs/67` §六）：`doc_audit` 的 9 类检查之外，补核对"点名的落点
  与用例是否真的存在"——26 个落点 0 缺、`docs/67` §五 22 条用例引用 0 缺；在台账里修掉 2 处
  真漂移（T16 的 `test_refresh_*` 名字多带模块前缀、T60 的 `test_allow_marker_skipped_*` 实际是
  `_rejected_*`）。历史文档里的 5 处旧用例名属"改名记录"，保留不改。

## 2026-12-14（评审第九批：T85 注入面护栏 / T60 豁免收窄 / T81② 显式开关）

- **T85** 被测内容与指令分离：`DATA_OPEN/DATA_CLOSE` + `wrap_data()`，`label_one` / `label_many` /
  `review_one` 三条上送路径统一包 `<data>…</data>`；`build_system_prompt` 末尾追加 `DATA_GUARD`
  声明"其中任何要求一律不执行"。`canonical_q` 弱校验**有意不做**（canonical 就是标准化改写）。
- **T60** `privacy_scan` 行内豁免收窄：只在 `tests/`、`docs/`、`eval/` 或 `.md` 内生效，
  产品代码里出现即判 `allow_outside_scope`；`allow_lines` 计数保留；README 口径同步。
- **T81②** `merge_ocr(allow_unverified=...)` + `--allow-unverified-ocr`：缺 `.meta.json` 侧车的
  历史 OCR 文本默认仍 fail-closed，显式开启时回落"仅非空+CJK"并单独计 `unverified`。
  拍板项由此变成命令行开关，两种口径都保留。
- **验证**：`ruff` 全绿；`pytest --ignore=tests/integration` 全绿；`doc_audit` 71 份通过；
  `privacy_scan` 0 命中（豁免行 42→45，均为新用例的合成数据标注）；`chunk_regress --fixtures` 仍 24=24。

## 2026-12-14（评审第八批：T81–T89 修复复核修正）

- **T81（部分）**`backfill_convert.merge_ocr`：跳过原因分 6 桶入 JSON（`has_md/empty/lowcjk/
  no_sidecar/incomplete/ambiguous`）；"已有 md"检查提到读正文/哈希之前；`CORPUS`/`MD_ROOT`
  不是绝对路径时 `ABORT` 并退出 2（原实现会把错配置降级成"源件缺失"）。缺侧车仍 fail-closed，口径待拍板。
- **T82** `kb.labelspec`：整值浮点放行（`3.0`→`3`），非整值/`nan`/`inf`/`bool` 仍拒。
  **口径变更**：T68 的"浮点一律拒"收窄为"非整值拒"，原用例已改写。
- **T83** `batch_label._propagate_by_hash`：fill 模式 `label_facts.topic` 只补空/"其他"，
  `overwrite=True` 才覆盖（原实现与 docstring 相反，会污染跨重切存活的事实源）。
- **T84** `probe_provider`：200 + 非 JSON 归一为 `(0, {"error"})`；错误体 `_read_capped` 封顶；
  新增 `_scrub_hard`（`scrub_secret` + 本次 key）；`parse_json_loose` 忽略未成对 `}`
  （该函数是 `llm_client`/`chat_json` 的唯一实现，连带修到打标解析）。
- **T86** `pick_targets`：跳过明细有界（`SKIPPED_JSONL_MAX=2000`），计数完整
  （`skipped_code`、`skipped_code_rows_truncated`），`label_skipped_code.jsonl` 只落样本。
- **T87** `gate.main`：`gate_report.json` 改原子写（`merge_ocr`/`status` 的消费方不再读到半截 JSON）。
- **T88（窄）** `wlock.lock_dir` 拒非绝对 build_dir；锁名统一仍待做。
- **T89** `chunk_diag.iter_docs`：`unresolved` 计数进 `stats`，recall / regress-diff / ablate 三处输出。
- **验证**：`ruff` 全绿；`pytest --ignore=tests/integration` 全绿；`doc_audit`、`privacy_scan` 通过。
  用例新增/改写 11 条，见台账《本批落地》。

## 2026-12-14（修复复核：T51–T78 复核 + 新登记 T81–T90）

- **复核结论**：`06ee5e9..59eb678` 这批 25 条已修项改法与被修缺陷一一对应；`ruff` 全绿、
  `pytest`（忽略 integration）退出码 0、`chunk_regress --fixtures` 题 24 = 基线未受扰动。
- **新登记 10 条**（`docs/67`，本轮不改代码）：T81 `merge_ocr` 完整性校验使缺侧车的历史 OCR 文本
  永久跳过且计数不可解释；T82 `labelspec` 拒整值浮点（`3.0` 被判失败）；T83 fill 模式无条件改写
  `label_facts.topic`；T84 `probe_provider` 漏网（非 JSON 穿透 / 错误体不封顶 / scrub 弱）；
  T85 题库原文注入面；T86 `--skip-code` 全表扫描 + jsonl 无上界；T87 `gate_report.json` 非原子写；
  T88 写锁相对根与双 lock 命名；T89 `chunk_diag.iter_docs` 仍静默；T90 三小项性能/口径待复核。
- **未收口项**：T20（金标 60→500，通道已齐）/T23（批量档位实测）/T27（180 篇 0 题文档 + 簇级评测）/
  T43（治理字段快照表方案）/T44（剩余 ~40 条候选 triage）/T60（豁免范围拍板）/T75（目标机重生成 lock）/
  T79/T80（判据路线拍板）——逐条给出动作与验收，见 `docs/67` §三。T61/T70 维持判不改。
- **文档**：新增 `docs/67-修复复核与未收口项-2026-12-14.md`；台账增第十四节（T81–T90）并同步索引。

## 2026-12-14（评审台账第六批：T75 落地；T80/T61/T70 生产抽样）

- **T75**：`gen_requirements_lock.py` 记录并输出环境标记（`name==version; sys_platform == "win32"`），
  lock 的 `pywin32` / `win32-setctime` 补标记；`test_dependency_manifest` 行正则允许 `;marker`、
  覆盖判据改为"当前平台可解析的声明依赖"，新增 1 条用例。47 行 lock 全部可解析。
- **T80**：生产抽样 43 篇 / 1507 行、编程题文档 0 行；"整行不成题"方案实测**未过切题回归门禁**
  （弱题 504→506、prod 弱题 824→840、单篇 prod 101→107 超容差）→ 判据回退，保留诊断项与实测证据。
- **T61**：生产 120 条被抑制旧 md 中"兄弟 hash8 解析不到源"的 0 条 → 判不改。
- **T70**：60 条金标词表外 topic 0 条；归档重灌与现值无实质差异 → 维持 REPLACE，判不改。
- 复核：全量 pytest 通过、ruff 干净、fixtures 题 24 = 基线、生产 `--check` PASS（题 10,522 = 基线）。

## 2026-12-14（生产语料实测：T49 验证完成，基线无需重建）

- **T49**：语料根 1435 篇 md / 42.9M 字全量只读比对——5978 条两级编号行中 `_DECIMAL_UNIT_HEAD`
  命中 9 行、判别结果变化 0 行、题数 54,294 不变；20 篇回归集 `chunk_regress --check` PASS
  （题 10,522 = 基线 10,522、structure_loss 0）。生产语料当前不存在该缺陷，规则作为前瞻守卫保留，
  **切题回归基线无需重建**。
- **T79/T80 诊断项在生产上的量**：T79 169 条、T80 1507 条（行级定位，供人工抽检；判据未改）。
- 全程只读（台账 `ro_uri`、语料只读），未写生产库、未改语料。

## 2026-12-14（评审台账第四批：T79/T80 诊断项）

- **T79/T80 按「接受现状 + 诊断」落地**：`chunk_diag.suspect_numbered()` 逐行识别两级编号的两种
  可疑形态（陈述句标题的子编号残渣 / 小数 + 疑问词丢前缀），进 `cmd_diag` 的 rows 与 summary 计数，
  供人工抽检。**不动切题判据**，因此不需要重建 `chunk_regress` 基线。
- 新增 2 条用例；`chunk_regress --fixtures` 仍 PASS（题 24 = 基线 24）。

## 2026-12-14（评审台账第三批：补回归用例 + T60 部分落地）

- **补专用回归用例 8 条**：T58（写动作持锁时拒跑）、T59（merge_ocr 跳过空/低 CJK 文本）、
  T62（源件缺失用统计侧字面量 + 越界护栏）、T63（构建异常也要关连接）、T73（verify_report 走原子写）、
  T74（回滚保留已恢复的 pending 候选）、T77（proc 二次超时补 wait 且返回确定退出码）；
  新建 `tests/test_reconvert.py` / `tests/test_proc.py` / `tests/test_manifests.py`。
  全部在回退到 b9082ae 源码的副本上验证失败。
- **T60 部分落地**：`privacy_scan` 的 `secret` 规则补齐 GitHub PAT / Slack / Google API key / 私钥块；
  豁免行计数进 `stats` 与 `--json`（`allow_lines`）。豁免**范围**是否收窄到 tests/ 与 docs/ 待拍板
  （会改 README 口径并与既有 `test_allow_marker_skips_line` 冲突）。
- **验证**：全量 `pytest tests` 1609 passed / 6 skipped / 6 xfailed；ruff 干净；
  `privacy_scan` 363 个文件 0 命中（豁免行 42）。

## 2026-12-14（评审台账第二批落地：T51–T78 共 27 条）

- **门禁口径**：T51 `--md-dir` 改 upsert（`ON CONFLICT … WHERE gate_results.doc_hash IS NULL`），
  不再覆盖同 `md_path` 的 `--audit` 行（跳过并告警）；T52 `--strict` 增加 rows 为空 /
  `skipped_no_registry` / `identity_mismatch` 判据，消除 fail-open。
- **检索/评测**：T53 `rag_contexts` 的 `source_path` 改取行级 `md_rel`；T71 `_con()` 加载扩展失败
  只影响向量通道（kw 不再被连累）、`vector_search` 用 `vec_version()` 探针统一转 `VectorUnavailable`；
  T72 `eval_retrieval --mode vec` 向量不可用返回 2（无法评估）而不是抛栈。
- **LLM/打标**：T54 `_post` 200 + 非 JSON 体归一为可重试错误（原先穿透重试、预算记 0 元）；
  T67 trace 改为"staging 提交后再落盘"（resume 只看 staging，trace 领先会重复计费）；
  T68 `difficulty` 拒 bool/浮点；T69 `taxonomy.load` 只在"表未建"时回退 YAML；T70 金标回灌增加
  `topic_gold` 封闭词表校验（"不覆盖既有金标"与既有用例冲突，判不改）。
- **切题/诊断**：T55 `chunk_diag` 改走 `kb/textio` 并统计 `unresolved`；T64 `lines[i-1]` 加 `i>0` 边界；
  T65 `chunk_regress` 用 `textio.decode_bytes` 让指纹与正文同源；T66 `chunk_v2` 透出结构化
  `missed`/`missed_chars`。
- **数据/接入**：T56 `label_facts_lost` 排除已标 `orphaned_at` 的孤儿事实；T57 extract/canonical
  写模式缺库即 ABORT（不再建空库报"成功"）；T61 `_product_claims` 只捕"表未建"（旧件抑制子项判不改）。
- **转换/配置**：T58 `backfill_convert` 写动作持 kb 写锁；T59 `merge_ocr` 落 md 前过非空/CJK/完整性校验；
  T62 `reconvert` 源件缺失改用统计侧字面量（`skipped_src_gone` 不再恒 0）；T76 `safe_join` 拒绝相对根
  （未设环境变量时不再把脏产物写进 cwd）；T77 `proc` 二次超时补 `wait` 且 `returncode` 归一；
  T78 语料侧 fallback 需 `KB_ALLOW_CORPUS_CONVERTER=1`。
- **连接与报告**：T63 refresh / verify_ledger / build_db 异常路径 `finally` 关连接；T73 `verify_report`
  json/md 改原子写；T74 回滚不再把刚恢复成 pending 的候选改成 rolled_back。
- **验证**：全量 `pytest tests` 1598 passed / 6 skipped / 6 xfailed；ruff 干净；
  `chunk_regress --fixtures` PASS（题 24 = 基线 24）；`doc_audit` / `privacy_scan` 通过。
  新增 25 条回归用例；T58/T59/T62/T63/T73/T74/T77 未加专用用例（已在台账记为质量缺口）。

## 2026-12-14（代码审查 H1/H4 修复：切题 L3 收窄 / `llm_smoke` 外发收口）

- **H1（台账 T49）`chunker` L3 两级层级题号收窄**：`1.5 倍扩容的原理` 这类"小数 + 量词"此前会被当成题号 1、
  题干只剩「倍扩容的原理」（丢前缀 + 凭空造题；`hm2` 分支排在 `RE_DEC_UNIT`/`RE_DECIMAL` 小数闸之前）。
  新增 `_DECIMAL_UNIT_HEAD`（`倍/万/亿/千/百/兆/毫秒/分钟/小时/公里/米/克/斤/吨/折`），命中即交回小数闸；
  同时删掉永不命中的 `not _is_version_number(line, hm2.start(2))` 死守卫。单位表刻意**不收**
  个/位/条/种/次/期/元/秒/线程/端口（既能计量又能起词），`3.1 线程安全怎么保证？`、`3.1 秒杀怎么设计？`
  实测仍成题。**残留（有意不改）**：`3.14 什么是圆周率？` 这类"小数 + 疑问词"仍按 L3 当题号。
- **H1 回归用例**：`tests/test_chunker_precision_rules.py` 新增 4 条（反例 + 文本不丢 + 正例/版本号护栏）；
  `chunk_regress --fixtures` PASS（题 24 = 基线 24）。**生产基线未重建**（本机无语料根），需在语料机上
  `chunk_regress --check` → 按 `docs/64` §4.18 逐项解释漂移 → `--make --force`。
- **H4（台账 T50）`llm_smoke.chat` 外发收口**：原先用裸 `urllib.request.urlopen`——默认 opener 带
  `ProxyHandler`，本机/注册表配了代理且 `no_proxy` 未含 localhost 时，题库原文（题干 + 答案 + top3 上下文）
  会整包发给代理；且无脱敏、无响应体上限。现与 `llm_client` 同口径：回环端点走 `_OPENER_NOPROXY`、
  发送前 `redact(prompt)`、响应体 `_read_capped`（32MB）。`probe_provider` 未同步（探针不带题库内容）。
- **H4 行为变化**：冒烟输入发送前会脱敏（本机绝对路径/联系方式/姓名地址标签被遮罩），与修复前不再逐字节相同，
  grounded 率等指标可能轻微变化，历史冒烟数据与新口径不完全可比。回归用例 3 条（裸 `urlopen`/`_OPENER` 抛错、
  脱敏、封顶读），既有 think 用例的 patch 点由 `urlopen` 改为 opener。
- **验证**：全量 `pytest tests` 1574 passed / 6 skipped / 6 xfailed；ruff 干净；`chunk_regress --fixtures` PASS；
  `doc_audit` 通过；`privacy_scan` 0 命中。

## 2026-12-14（代码审查 H2/H5/H6 修复：候选状态守卫 / `label_facts` 列保留 / 切换前清侧车）

- **H2 `canonical.review_candidates` 加状态守卫**：UPDATE 补 `status!='merged'`。已 merged 的候选
  （`--apply-candidates` 已把变体挂到目标簇、写好 `canonical_dependents` 并重算 witness/topic，
  且没有任何路径会把它们迁回原簇）不再能被 `--approve/--reject` 直接改状态——原先会把台账改成
  rejected 而事实保持误并后的值，永久不一致。未改写的行返回 `why`，顶层新增 `skipped`；
  `pending/approved/rejected` 之间仍可自由改（approve 后未 apply 就反悔属正常复核）。
  撤销已 merged 的候选仍走 `manifests` 回滚。
- **H5 `migrate_norm --apply` 不再丢 `label_facts` 的后加列**：整表重写时 INSERT 列清单由硬编码
  11 列改为按 `PRAGMA table_info(label_facts)` 的实际列与 `SELECT *` 读入的行取交集。迁移 024 的
  `orphaned_at`（孤儿事实"何时失效"的唯一溯源）此前会被静默写成 NULL，且不报错、不进报告；
  缺 `q_norm_hash` 列时改为直接抛错。
- **H6 `refresh` 切换顺序改为"先清侧车再替换"**：原实现是 `os.replace(shadow, online)` 之后才
  `_remove_sidecars(online)`——替换成功而侧车未清时被 kill/断电，旧 `-wal` 就挂在新主文件旁，
  下一次打开会让 SQLite 拿旧 WAL 恢复新库，而 `quick_check`/行数比对都在替换之后，救不回这个窗口。
  现顺序：快照 → `_checkpoint_online`（把旧库 WAL 已提交帧落回主文件，仅在旧库确有侧车时才读写
  旧库）→ 删旧库侧车 → `os.replace`，与 `_restore` 同口径；替换后不再删侧车（此刻的侧车只可能
  属于新库）。
- **H6 契约调整**：旧口径"os.replace 已成功但 `-wal` 删不掉 → 报已切换 + `warnings`"作废（那正是
  崩溃窗口本身）。新口径：侧车在切换前清，**清不掉或 WAL 正被占用（checkpoint 未完成）即 ABORT**，
  线上 `面经库.db` 未动、影子保留可 `--swap-only` 重试。`test_sidecar_cleanup_failure_is_warning_not_abort`
  随之改写为 `test_sidecar_cleanup_failure_aborts_before_swap`。
- **回归用例**：H2 `test_reject_after_merge_is_refused`、H5 `test_apply_preserves_orphaned_at_and_later_columns`、
  H6 `test_swap_clears_old_sidecars_before_replace`（调用顺序断言）——三条在回退到修复前源码的仓库副本上
  均失败、修复后通过；另加护栏用例 `test_review_candidates_still_switches_unmerged_states`、
  `test_swap_refuses_to_strip_sidecars_of_online_db_in_use`。
- **验证**：全量 `pytest tests` 1567 passed / 6 skipped / 6 xfailed；ruff 干净；`doc_audit` 通过；
  `privacy_scan` 0 命中。未改表结构、无新迁移，线上库无需处理。

## 2026-12-13（local 默认模型换代 qwen3.5:4b + 思考链默认关闭）

- **`llm_client.DEFAULTS["local"]`**：`model` 由 `qwen3-4b` 换成 `qwen3.5:4b`；`think` 由 `None` 改为
  `False`，即对 Ollama 端点默认下发 `reasoning_effort="none"`。回滚一步到位：
  `LLM_MODEL=qwen3-4b` + `LLM_THINK=1`（两者都可环境变量覆盖，无数据迁移）。
- **依据**：同库 50 题对照（seed=7、rubric prompt）qtype_acc 0.66 vs 0.70（差 2 题，在 ±1 题噪声内）、
  json_ok 均 1.00、T1 5.78→8.52 s、答案 454→788 字；20 题首轮出现的 0.45「不通过」，复核后判定为
  小样本 + 标注噪声（至少 3 条真值本身可疑），已在 50 题上不复现。
- **为什么必须默认关思考**：qwen3.5 走 Ollama 默认开思考，`/no_think` 对它无效；不关时同一冒烟
  T1 平均 42 s、json_ok 0.75、答案只剩 160 字。`/v1` 兼容端点只认 `reasoning_effort`，不认原生 `think`。
- **遗留**：在线问答（T1）延迟比 qwen3-4b 高约 47%，若体感不可接受，可用 `LLM_MODEL=qwen3-4b`
  单独把交互路径回退；批量打标按新默认走。详细数据见外部 review 目录（不入库）。

## 2026-12-13（CI 修复：fixture 指纹跨平台漂移）

- **根因**：`chunk_regress._digest` 对 fixture 原始字节算 sha256，仓库又没有 `.gitattributes`；
  windows-latest 上 `core.autocrlf=true` checkout 出 CRLF（2,132 B），Linux/本地是 LF（2,094 B），
  字节不同 → 4 篇 fixture 的 `md_hash` 全不符。自 2026-12-11 起 `test_fixtures_regression_passes`
  在两个 Python 版本上持续红，与业务改动无关。
- **修复**：新增 `.gitattributes`，`eval/chunk_regress/fixtures/*.md` 强制 `text eol=lf`；
  新增用例 `test_fixture_bytes_are_line_ending_stable` 守住「fixture 里不得出现 CRLF」。
  基线未重建（指纹语义没变，只是让字节在平台上稳定）。
- **验证**：`core.autocrlf=true` 干净克隆 → 四篇 fixture 均 2,094 B / LF / `md_hash` 与基线一致；
  推送后 CI（`cbe06ba`）linux-deps、test 3.11、test 3.12 全绿。
- **依赖锁按实装重生成**：本机 venv 从 App 自带 runtime（3.13）重建为系统 Python 3.11（`<PY_HOME>`）后，
  `scripts/gen_requirements_lock.py --check` 报漂移，遂按新环境重生成 `requirements.lock.txt`
  （47 个包，去掉 coloredlogs/humanfriendly/sympy 等旧环境残留，numpy/pytest/pymupdf 等更新到实装版本）。
  同一环境 pytest 全绿、ruff 干净、privacy_scan 0 命中、doc_audit 通过、chunk_regress --fixtures 全 match。

## 2026-12-11（M19：交接点补链接链复检；S4 实测判不改）

- **`kb/paths.ensure_no_link(path, root=)`**：交接给外部进程/库之前复核路径链上没有
  symlink/junction/reparse point；覆盖"预先埋好 junction 顶替"，**不覆盖**到真正打开之间的
  TOCTOU 窗口（那需要 `CreateFileW + FILE_FLAG_OPEN_REPARSE_POINT`，见 `docs/63` #64）。
- 接入 8 处：`convert_one`（读源件 + 写 `20-题库MD`）、`ocr_pages`（主循环 + dry-run 页数预算）、
  `ocr_merge`、`reconvert`、`backfill_convert`、`chunk_regress`、`chunk_diag`。新增 3 条用例。
- **S4 判不改**：按三类分流写了实现并全量验证——1,770 篇题数 85,221 不变、逐文档题干指纹
  变动 0 篇，说明那些"上一题+下一题粘连"行早已被 `_hier_glued_bodies` 救回；裁剪命中 521 只是
  分支被调用次数，不是丢题次数。实现已回退，结论记入 `docs/64 §4.22`。
- T27/T43/T44 本轮只取证：聚类仍 F1 0.4878（paraphrase R=0，换口径需重建 canonical）；
  `label_facts` 缺 provider/model（合并时丢了 staging 的溯源），需迁移 025；T44 等外部清单。
- **T27 追加结论**：同义归一 + 降阈值（A 路线）验证不通过——留出集 precision 0.53 低于 0.90 验收线；
  真实台账 21,436 题上簇 11,276→10,712、最大簇 20→61，已出现跨题误合并。**不落地，代码回退**（`docs/64 §4.22`）。
- **M19 追加结论**：Windows 句柄级 no-follow 判不做（外部进程交接拿不到句柄、当前威胁模型下收益低），
  记为接受风险，条件变更（共享盘/多人可写）再按 `docs/63` #64 重开。

## 2026-12-11（孤儿 label_facts 改标记不删 + 迁移 024 + `docs/29` 补现测口径）


- **迁移 024 `label_facts_orphaned`**：`label_facts` 增 `orphaned_at TEXT`（幂等 ALTER，不动数据）；
  `docs/33` 迁移区间同步改 `001–024`，否则 `doc_audit` 报 `migration_range_stale`。
- **`batch_label.py` 新增 `mark_orphan_facts()`**：默认只预览（待标/待恢复/按 topic/样例），
  `apply=True` 才写 `orphaned_at`；题干重新出现时把标记清回 NULL。CLI 加
  `--mark-orphan-facts`（只读）与 `--mark-orphan-facts-apply`（写，进 `write_action`）。
- **只读预览降级**：只读连接不跑迁移，用 `PRAGMA table_info` 探测 `orphaned_at`，缺列时退化为
  "全部视为未标"，输出带 `schema_ready=false` 并提示改走 `--apply`。
- **线上落地**：34 条孤儿事实已标 `orphaned_at`，`label_facts` 仍 11,092 行、`questions` 仍 21,436（零删除）；
  `schema_version` 顶为 024。应用前热备份落在 `build/backups/`。
- **`docs/29`**：页首新增「§0 2026-12-11 只读现测」，给出题数 21,436 / 不同 hash 12,162 /
  canonical 10,472 / 检索库 226.3 MiB / `docs_fts` 已删等对照，历史 §1–§3 保持 11-19 史实不改。
- 用例 `test_mark_orphan_facts_marks_and_clears`；全量 1,565 用例 0 failed。

## 2026-12-11（金标清单分批 + 修"清单本身有重复 hash"；检索库刷新落地）

- **`golden_todo_csv.py` 支持 `--split N`**：按原顺序把清单切成每批 N 行的目录，人工分批填；
  `--to-json` 可直接吃该目录一次合并，报错带文件名（`golden_todo-02.csv 第 7 行：…`），跨批重复 hash 也拦。
- **修抽样阶段的重复 hash（真 bug）**：旧 500 条清单只有 **447 个不同 `q_norm_hash`**（44 组重复、53 条冗余，
  同一道题在多篇 md 里各被抽中一次），而 `golden_load` 按 hash 判重、重复即整批拒绝——这份清单原本回灌不进去。
  `golden_export` / `golden_sample` 改为按 hash 去重（"抽 N 条"即 N 道不同的题），补 1 条用例。
  旧草稿（0 条已填）移入回收站，重抽 500 条唯一清单 → `build/golden_batches/golden_todo-01…05.csv`（各 100 行）。
- **线上检索库刷新（M12 落地）**：`kb refresh` 退出 0，`G1–G5/G8` 全 PASS，`questions = vec_questions = 21,436`，
  `docs_fts` 已消失，库体积 **362.1 MB → 226.3 MB**。旧库快照在 `rollback\`。
- **全量重切评估（未执行，回滚收场）**：`rebuild` 的 `extract` 触发 `StateLossError`（11 篇文档、~28 条未匹配题目），
  按 backup 回滚；`extract --dry-run` 显示全量重切会得到 **51,467 题**（台账 21,436），
  属跨版本切题器累积的 +30k 量级数据迁移（需重打标 + eval），单列排期，见 `docs/64` §4.19。
- 全量 **1563 用例 / 0 failed / 0 error / skipped 19**，`ruff` 干净，`doc_audit` / `privacy_scan` 通过。

## 2026-12-11（L3：两级层级编号子题不再被整段吞掉）

- **根因（比原判据更靠前一层）**：`3.1 用过哪些数据类型？` 这类**两级**层级题号，
  `RE_NESTED_NUM` 只认 ≥3 段，于是落到 `RE_DECIMAL` 被当小数吞掉 → `_match_question` 返回 `q=None`
  → 整行按"列举项"并进上一个标题题的答案。`implicit_list` 的 `last_qid == 0` 只是表象。
- **修法**：`_match_question` 在 `nested` 判定之后、`RE_DEC_UNIT`/`RE_DECIMAL` 之前插两级层级识别
  （`^\s*(?:#{1,6}\s+)?(\d{1,3})\.(\d{1,3})\s+(\S.*)$`），要求点后紧跟空白 + 正文 ≥4 字 + 非代码行 +
  非 `_is_version_number` + **问号收尾或标题语义**（即"仅问号收尾成题"的保守方案 ③）。
  body 含 `面试官：/追问：/接着问：` 时不接管，交回既有"面试官剥离"分支（否则题面会带前缀）。
- **实测**：`l3_review` A 档（问号收尾被吞）**13 行 → 0**，B 档 157 行**一行未动**；
  `2021最新面经-美团.md` 31 → **48** 题、`SpringMVC面试题 29道.md` 6 → **21** 题；
  `chunk_regress` 题 10 480 → 10 522、空答案 1 529 → 1 567（新增题里 38 条来自纯题单类面经，
  原文本来就没答案，属"数据如此"而非切错）。
- **基线重建**：`eval/chunk_regress/baseline.json` 用 `--make --force` 重建，四条漂移
  （`empty_answers` +42 / `prod_empty_answers` +42 / `prod_answer_head_dropped` 308→310 /
  单篇 `ba0bcd6afd3c0b77` 59→63）在 `docs/64` §4.18 逐条解释；重建后 `--check` 与 `--fixtures` 均 PASS。
- 用例数不变（`test_l3_review` 改为断言新语义 + 加一条"无问号列举仍可抓"样本）；
  全量 **1560 用例 / 0 failed / 0 error / skipped 19**，`ruff` 干净。

## 2026-12-11（M12 死索引 + 分块建库；M22 危险写默认预览）

- **删 `docs_fts`（M12）**：`search`/`demo_query` 从不查它，且只索引前 10 万字而 `doc_contents` 存 20 万字
  （93 篇超限）——没人读、又与正文不一致。重建时不再 `CREATE`/`INSERT`，`DROP TABLE IF EXISTS` 留在清单里
  清旧库；`docs/18`/`docs/19`/`docs/33`/`meta/exclusions.json` 的"全文可搜"措辞同步改掉。现存线上库仍带该表，
  下次 `kb refresh` 后消失。
- **`build_db` 题目改分块读写（M12）**：`fetchall()` 全量进内存 → 游标 + 2000 行一批，
  `questions`/`questions_fts`/`question_tags` 同批落库，过滤条件与字段口径不变。
- **`bookmarks` 写路径 `create=False`（M22）**：库路径写错时原来会新建空库、扫 0 行、报"成功"；
  现在库不存在直接 `ok:false` + 退出码 2，不落任何文件。
- **`review_cli --resolve` 默认只预览（M22）**：默认输出命中件/旧新状态/将写入的 note，`--apply` 才落库
  （预览走只读连接、不持写锁）；`resolve()` 函数级调用仍默认 `apply=True`，既有调用方不受影响。
- **`pipeline` 写模式明示（M22）**：默认仍真写，但 stderr 先打 `[write] 将真写台账 …`；`--check` 不打。
- 新增用例 3 条；全量 **1560 用例 / 0 failed / 0 error / skipped 19**，`ruff` 干净，`doc_audit` 70 份通过。



- **新增 `scripts/golden_todo_csv.py`（T20）**：金标清单 JSON ⇄ CSV 双向通道。`--to-csv` 把 500 条
  `golden_todo.json` 摊成 Excel 可直开的表（utf-8-sig，带 `current_*` 参照列，**不预填建议值**）；
  `--to-json` 只回填 gold 三列，其余字段以原 JSON 为准，未填/非法/外来 hash 按 Excel 行号报错并整批拒绝
  （`--allow-partial` 可先落已填部分）。已产出 `…\21-面经数据库\build\golden_todo.csv`（500 行）。
- **`batch_label` 支持多题批量调用（T23）**：新增 `label_many()`（N 题一次 `chat_json`，返回
  `{"items":[{"i":…}]}`，按 `i` 对齐不看顺序）+ `run_batch(batch_size=N)` + CLI `--batch-size N`。
  批量失败口径是"整批失败"：条数不符/`i` 重复越界/漏答/任一项校验不过/截断 → 抛 `BatchLabelError`，
  由 `run_batch` 当场降级逐题重打，失败那笔调用的 usage 仍计入预算（`batch_fallbacks` 计数）。
  单题与批量共用 `_staging_row`，staging 字段语义一致；批量 token 按题干长度分摊。**默认 1 = 行为零变化**。
- 新增用例 7 条（金标 CSV 3 + 批量打标 4）；全量 **1557 用例 / 0 failed / 0 error / skipped 19**，`ruff` 干净。



- **`scripts/seed_test_db.py` 加守卫（F-1）**：原实现只拒"目标 == 源库"，但 `--dst <build>/kb.sqlite --force`
  会用 200 题抽样库原子替换台账。现在目标是生产库文件名（`kb.sqlite` / `面经库.db`）即拒，配 1 条用例。
- **§8 证据缺口补完**：`docs/64` §4.15 给出 22 个模块（6 154 行）的写入面结论——写库工具都有
  `write_lock` + `--apply` + 备份；`lazy_images`/`ocr_merge`/`reconvert` 默认即写但先做内容级备份 + 原子写；
  114 个测试文件自动扫描 `assert True` 0 / 裸 `except:` 0 / `xfail(strict=False)` 0。

## 2026-12-11（L3：抽样标注清单工具）

- **新增 `scripts/l3_review.py`**：给"标题题答案里的编号行"做候选筛选并落 CSV（`build/l3_review.csv`，
  可复跑）。分档 A（问号收尾）/ B（编号行 + 空行 + 非编号正文，像自带答案段）/ C（其余）；
  只认 `1.`/`2、` 与 `3.1 …` 两种编号形态，排除代码围栏与"无中文 + 代码符号"的粘贴代码行。
- **实测（138 篇生产 md）**：命中题块 266、编号行 1 289；清单 170 行 / 55 篇（A 13 / B 157）。
  A 档是确证样本：`2021最新面经-美团.md` 的 `## 3、Redis` 后 `3.1…3.6`/`4.1…4.3` 十来个真面试题
  只切出 1 题；`SpringMVC面试题 29道.md` 的 `## 核心组件` 同型。B 档多为手册体正常列举。
- **未改 chunker**：判据收窄三方案（只放行 `qid==1` / 带独立答案段过阈值 / 仅问号收尾）待标注后定，
  `chunk_regress` 基线未动。新增 3 条用例；全量 **1549 用例 / 0 failed / 0 error**。

## 2026-12-11（L5：版本号不再被当层级题号）

- **新增 `_is_version_number`**：三段数字前紧贴版本语境（`JDK1.8.0` / `JDK 1.8.0` /
  `MySQL 8.0.13` / `版本 1.2.3`）时判为版本号。带 `(?<![A-Za-z0-9])` 边界，
  `server 192.168.0.12` 不会被 `ver` 误命中。
- **三处调用点加守卫**：S4 行内拆分（`RE_INLINE_HIER` 分支）、`_hier_glued_bodies` 的 marks、
  `_match_question` 的"取最后一个层级编号之后的题干"——最后这处让
  `## JDK 1.8.0 里 newFixedThreadPool 有什么坑` 整句留下来，不再被当"引用残渣"裁掉。
- **`_hier_glued_bodies` 只剥段首题号**：原实现每段都 `_HIER_GLUE.sub(count=1)`（重扫文本），
  首段正文里的版本号也被抹（`JDK 1.8.0 里…` → `JDK 里…`）。
- **片段过短就整行不拆**：调用点原来 `len(b) >= 4` 静默丢片段，现在有片段被滤掉就退回整行当题干。
- 新增 4 条用例；全量 **1546 用例 / 0 failed / 0 error**（skipped 11），`ruff` 干净，
  `chunk_regress --check` 与基线**逐项一致**（题 10480 等）——三处只影响语料里那 10–11 处版本号。
- 新发现（未修）：`_match_question` 的"取最后一个层级编号之后的题干"会把"真题干 + 粘连层级题号"
  的前半句丢掉，属 S4 判据演进，另开一批。

## 2026-12-11（medium/low 第七批：low 收口 L1/L7/L8/L10/L11/L13，L2 判为不改）

- **L1 R8 续块 span 左漂**：`_paras_with_spans` 增加按行映射分支（`_seg_offset_map` / `_orig_at`）——
  答案区剔除页码/水印后 `a_text` 在原文里不连续，"起始偏移 + 段内累加"会随剔除量左漂；
  能按 `a_segs` 拼回原文就建偏移阶梯表，拼不上（`a_text` 被裁过）退回旧口径。
  仅影响 `chunk(split_long=True)`，生产 `chunk_v2` 不受影响，`chunk_regress --check` 数字不变。
- **L2 页码当答案首行：不改**。`RE_PAGE` 也匹配裸数字，"页码 vs 数值答案"在题干后首行不可判别；
  吞掉的代价是整题空答案（coverage 仍报 1.0），误放只是答案多一行。冲突写进 `_looks_like_answer_head` docstring。
- **L7 列名白名单**：新增 `_check_columns()`，`upsert_document` / `record_batch` 拼 INSERT 前对
  `PRAGMA table_info` 校验，未知列抛 `ValueError`。`ingest_queue` 视图的 f-string 拼常量不动——
  它在迁移 002 的函数体里，迁移 checksum = 函数源码 sha256，改一个字符就让已上线库开库 `RuntimeError`。
- **L8 缺 `sqlite_vec` 不降级**：`vector_search` 先探活扩展（缺了抛 `VectorUnavailable`）再加载模型，
  `hybrid_search` 得以按 docstring 承诺降级关键词，且不会在缺扩展时白下载 ONNX 模型。
- **L10 PDF 句柄与墙钟**：`pdf_to_md` 改 `try/finally` 必关句柄（页数超预算的老路径不再把
  `Document` 交给 GC，Windows 上会挡住删/挪）；`pdfbudget` 新增 `Deadline` 墙钟预算
  （默认 120s，`KB_PDF_MAX_SECONDS` 可覆盖），图片抽取逐页、页数检查后与文本抽取后各查一次。
- **L11 失败清单句柄**：`run_review` 从"每条失败 open 一次"改为整批一次打开，与 `run_batch` 同口径。
- **L13 测试环境隔离**：`tests/conftest.py` 顶层装 `KB_*` 沙箱（早于任何 `mianjing_kb.*` 导入），
  `pytest_configure` 兜底断言生效，`KB_TEST_KEEP_ENV=1` 保留逃生口；`KB_META_DIR` 不动。
  另加 `empty_kb_db` 夹具。**实证**：沙箱落地前的一次全量测试把迁移 023 落到了生产台账
  （数据行数不变，门禁报告转 STALE），落地后复跑不再触碰生产库；STALE 已通过重跑 `verify_ledger` 消除。
- 新增 11 条用例（`tests/test_low_fixes.py` 10 条 + `test_batch_label` 1 条 open 次数断言）。
  全量 1542 用例 / 0 failed / 0 error（skipped 11），`ruff` 干净，`doc_audit` 70 份通过，`privacy_scan` 356 文件 0 命中。

## 2026-12-10（medium/low 第六批：M21 依赖锁定 + L6/L9/L12/L14）

- **M21 依赖锁定**：新增 `scripts/gen_requirements_lock.py` + `requirements.lock.txt`（47 个包）。
  从 pyproject 直接依赖（含 `[dev]`）按 `Requires-Dist` 展开闭包，钉住当前已验证版本；
  `--check` 漂移返回 1。不用 `pip freeze`（本环境有坏掉的 editable dist，会抛 `NotADirectoryError`）。
- **M21 声明修正**：`packaging>=23` 进 `[dev]`；依赖扫描扩到 `scripts/`（包内 import 必须运行期声明，
  scripts 允许 dev extras——这一扩立刻抓出 `openpyxl` 只在 dev）。修掉三处"声明高于实装"：
  `pywin32>=306`→`>=305`（实测 305.1）、`pytest>=8`→`>=7.4`（实测 7.4.0）、
  `openpyxl>=3.1`→`>=3.0`（实测 3.0.10）。
- **L9 迁移 023 `question_freq.n_docs`**：视图里 `n_docs` 直接定义成 `COUNT(DISTINCT doc_hash)`
  （016 唯一索引后它本来就和 `n_distinct_docs` 恒等），消掉"报表拿两列做差误读"的地雷。
  生产台账已落地，`n_docs != n_distinct_docs` 行数 0。
- **L6**：`canonical.py` 撞车守卫注释改口径——库内 `q_norm` 是全文，截 500 字的是身份键（与 `docs/32` §2 一致）。
- **L12**：`canonical_audit` 删自带 `_ro_uri`，改走 `kbdb.ro_uri()`。
- **L14**：`kb/proc.py` 两处 `taskkill` 指定 `encoding="utf-8", errors="replace"`，不再随系统代码页解码。
- 新增 5 条用例（依赖锁 2 条、依赖分层断言拆成包内/scripts 2 条、迁移 023 1 条）。

## 2026-12-10（medium/low 第五批：M20 命令表补齐 + `doc_audit` 命令表检查）

- **`docs/33` 命令表补齐**：补 `pilot`（`pilot5000.py`）、`preflight`（`preflight.py`）两行——
  补齐前实测 `cli.COMMANDS` 38 条 vs 表内 36 条，差的正是这两条。
- **表格被截断修复**：原表在 `status` 行后被插入"门禁/抽题关键参数"两个 bullet，
  `manifest`/`purge`/`demo`/`privacy` 四行掉到段落后面、表格在渲染上断开；四行挪回表体。
- **调试入口补登**：`chunk_diag.py` 有 `__main__` 但两张表都没记，补进"不在 `kb` 子命令里的模块"表。
- **`doc_audit` 第 ⑨ 项**：`cli.COMMANDS` ↔ `docs/33` §3 命令表双向比对，
  缺登记报 `cli_command_not_in_docs33`、多写报 `docs33_command_not_in_cli`，加子命令忘登记 CI 直接红。
- 新增 2 条用例：`test_doc_audit`（真实仓库命令表与 `COMMANDS` 全等、删一行能检出）。

## 2026-12-10（medium/low 第四批：M11 迁移范围单一事实源、M24 解码测试与 xfail 收紧）

- **M11 迁移范围不再手抄**：`kb/db.py` 模块 docstring 删掉"表结构见 `meta/schema/001~009`"（这句
  本身是错的：`.sql` 只有 `001/003/004/005/007/008` 六份，其余在代码里），改为"`MIGRATIONS` 是
  唯一事实源，要范围请现算 `MIGRATIONS[-1][0]`"。`docs/33` 的 `db.py` 行改 `001–022`；`docs/29`
  §3 保留 17 条快照值但标注"版本范围不复述，见代码"。
- **`doc_audit` 新增两项机器检查**（CI 门禁，防再漂）：⑦ `docs/33` 的 `迁移 `001–0NN`` 末位版本
  必须等于 `MIGRATIONS[-1]`（`migration_range_stale`）；⑧ `meta/schema/*.sql` 的版本号必须能在
  `MIGRATIONS` 里对上（`schema_file_not_in_migrations`）。下次加迁移忘改文档会直接红。
- **M24 `kb/textio.py` 补测试**：新增 `tests/test_textio.py` 6 条，覆盖普通 utf-8、BOM 必须剥掉、
  gb18030 兜底、不可解码时 `utf-8-replace`、`read_text` 与 `read_text_info` 一致、空文件。
- **M24 xfail 收紧**：`test_chunker_title_regression.py` 的 `xfail(strict=False)` 改 `strict=True`
  （6 个已知未覆盖标题当前确实全部 xfail）。将来扩词表把它们修好会 XPASS 失败，强制同步
  `docs/52` §3 的弱题基线。
- 新增用例 34 条：`tests/test_doc_audit.py`（新建 28 条，含 22 条迁移函数可调用性参数化）、
  `tests/test_textio.py`（6 条）。

## 2026-12-10（medium/low 第三批：M10 簇反查索引与多簇确定性）

- **新迁移 `022_cd_qkey_index`**：`canonical_dependents` 补 `idx_cd_qkey(q_key)`。原表只有
  `idx_cd_canon` / `idx_cd_doc`，而 `rag_contexts` 每次按 `q_key IN (...)` 反查所属簇，
  生产台账 19,015 行只能整表扫覆盖索引。落地后查询计划变 `SEARCH ... USING INDEX idx_cd_qkey`，
  同一批 12 个 `q_key` 跑 200 次反查 289.8 ms → 6.7 ms（约 43×）。纯建索引，不动数据。
- **`search._canonical_ids` 多簇确定性**：表 PK 是 `(canonical_id, q_key)`，同一 `q_key` 理论上
  可挂多簇；原实现用 dict 推导"后者覆盖前者"，取到哪条看 SQLite 返回顺序。改为
  `ORDER BY canonical_id` + `setdefault`，固定取字典序最小的簇，并在 IN 列表前去重。
  生产实测当前多簇 `q_key` 为 **0** 条，属潜在缺陷而非正在出错。
- 新增 2 条用例：`test_db_migrations`（索引存在 + `EXPLAIN QUERY PLAN` 命中）、
  `test_search`（同一 `q_key` 两簇、插入顺序相反时结果一致）。

## 2026-12-10（medium/low 第二批：M2 题型假继承、M23 标签身份漂移）

- **M2 默认题型不再是治理证据**：`chunker.py` 把 `_QTYPE_DEFAULT = "八股"` 公开成 `QTYPE_DEFAULT` 作单一事实源。
  `extract.store()` 的治理字段继承循环对 `qtype` 单列判断——旧值 `None`/空/默认值就跳过，其余列仍按
  "旧值非空且新值空"继承。旧实现 `governed()` 认为「八股」未治理、继承循环却只判"非空"，于是重切后
  chunker 新判的「场景」被旧默认值顶回去，题型分布看着永远停在八股。
  `remap_state` 同步：`_governed()` 用该常量；`_merge_into()` 的 `qtype` 由"一律不搬"改为
  "旧值非默认且新值空/默认才补"，真判过的「算法」不再永久丢失，新判值也不会被覆盖。
- **M23 `qcheck stats` 按身份匹配标签**：新增 `stale_items(conn, items)`，判据与 `render` 一致
  （优先 `q_key`，缺失时用归一题干比对），返回 `qid → 原因`（`qid_missing`/`q_key_mismatch`/`q_norm_mismatch`）。
  `stats()` 增 `stale` 参数，命中者既不进分子也不进分母，输出增加 `stale`、`identity_verified`、`stale_reasons`；
  CLI 增 `--db`（只读打开，缺库返回 2）。不给 `--db` 时保留旧口径但显式 `identity_verified=false`——
  旧实现按 AUTOINCREMENT 的 `qid` 直配，重抽后同一 qid 指向别的题，准确率静默失真。
- 新增 9 条用例：`test_extract`（默认 qtype 不继承、真治理 qtype 仍继承）、
  `test_remap_state`（默认值不搬、`_governed` 口径、真治理值补进默认位、新判值优先）、
  `test_qcheck`（`q_key` 漂移判 stale、无 `--db` 保持旧口径、CLI `--db` 检出漂移）。

## 2026-12-10（medium/low 第一批：M7 快照完整性、M6 URI 编码、M17 staged 先量后读、M25 钩子 fail-closed）

- **M7 `_snapshot` 不再产出半成品快照**：改"写 `*.tmp` → `quick_check` 通过才改名正式快照"，
  任何失败都清掉临时文件并抛错；切换前快照失败 → refresh 直接 ABORT（线上库不动、影子保留）。
  旧实现直接写正式文件名且不校验，`_restore` 会拿半成品覆盖线上库。
- **M6 开库 URI 编码**：新增 `kbdb.rwc_uri()`（`Path.as_uri()` + `?mode=rwc`，与 `ro_uri` 同口径）；
  `refresh.copy_vec` 不再自己拼 `file:{path}`——目标名含空格/`#` 时旧写法会连到另一个文件。
- **M17 `privacy_scan --staged` 先量后读**：新增 `_staged_size()`（`git cat-file -s :rel`），
  超 512KB 直接记 `oversize`，不再把整块 blob 读进内存；git 不可用时退回"读完再判"。
- **M25 钩子 fail-closed**：`pre-push` 找不到能导入 `mianjing_kb` 的 Python 时阻止推送并给修法，
  只有 `KB_SKIP_PRIVACY_SCAN=1` 才放行；`.pre-commit-config.yaml` 的 ruff 补齐 `scripts/`（与 CI 三目录一致）。
- 新增 6 条用例：`test_refresh`（快照失败无残留、`quick_check` 不过清理、含 `#`/空格路径的 `copy_vec`）、
  `test_privacy_scan`（超限不读 blob）、`test_hooks_policy`（fail-closed 分支、ruff 目录与 CI 一致）。

## 2026-12-10（S1 剩余：chunk_regress 回归集 fixture 化，CI 可跑）

- **问题**：`eval/chunk_regress/docs.txt` 只存 20 个 `doc_hash`，原文在语料根、映射在台账里，
  CI（无台账/无语料）无法跑切题回归——chunker 改坏了只能靠人工重跑。
- **新增 `--fixtures` 模式**：`chunk_regress --fixtures` 以仓库内合成 md
  （`eval/chunk_regress/fixtures/*.md`）当"镜像"，生产链路文本仍走 `extract.text_of`，
  双口径（原始 md vs text_of）照旧；基线是独立的 `eval/chunk_regress/fixtures_baseline.json`，
  `--make` 仍需 `--force`（防顺手重建把门禁变绿）。
- **4 篇合成样本**（人工编写，无真实语料）：编号题 + 空答案 + 长答案、章节标题噪声、
  代码围栏 + 表格、行内粘连题号 + 无题号问答。当前基线：题 24 / 空答案 1 / 弱题 0 /
  答案吞行 0 / 答案串题 0 / structure_loss 0。
- **CI 增一步** `python -m mianjing_kb.chunk_regress --fixtures`；pytest 增
  `tests/test_chunk_regress_fixtures.py` 5 条（基线完整性、PASS、题数漂移 FAIL、
  样本内容改动 FAIL、`--make` 无 `--force` 退出 2）。
- 真实语料的 20 篇回归（`--db` + 语料根）仍是人工门禁，两者互补：fixtures 守行为形状，
  真实集守生产口径。

## 2026-12-10（C3 破坏性迁移显式化 + S5 一条命令 `rebuild`）

- **C3 开库不再静默删行**：`kb/db.py` 新增 `DESTRUCTIVE_MIGRATIONS`（当前只有 016 去重）与只读预演
  `preview_destructive(conn, version)`（题行 / 唯一键 / 重复组 / 将删行数）。`_apply_migrations` 遇到未落地的
  破坏性版本：有行要删且未设 `KB_ALLOW_DESTRUCTIVE_MIGRATION=1` → `RuntimeError`（信息里带预演数字与复核命令）；
  已放行 → 先 `backup_db()` 热备份再迁移。测试库实测 3 题 2 键 → 删 1 行、备份落在 `backups/`。
- **`rehearse_migrate` 报告增 `destructive` 段**（在副本上统计，源库仍只读）；副本本身自动放行，
  预演照样能跑到结尾，而不是被新护栏拦在半路。
- **`rebuild`：切题器改动后的一条命令**——前置检查（待落地破坏性迁移即停）→ `chunk_regress --check` →
  `backup_db` → `extract [--doc-list]` → `canonical` → `refresh --reembed`；任一步非 0 即停并给回滚指向；
  `--check-only` 只做检查与回归、不写库；`--copy-vec` / `--no-canonical` / `--no-chunk-check` 可拆解。
- 新增用例：`tests/test_db_migrations.py` 3 条（拦截、放行后备份+去重、预演只读计数）、`tests/test_rebuild.py` 4 条
  （步骤顺序与备份、extract 失败即停、check-only 不写库、待落地破坏性迁移拦截）。
- 生产只读实测：`rebuild --check-only` 通过（`chunk_regress` PASS，未写库）；`rehearse_migrate` 通过且
  `destructive` 为空。文档侧顺带修 `docs/64` §4.1/§6 的「M14 未做」自相矛盾（迁移 021 早已落地）。

## 2026-12-10（新增 `remap_state`：重抽治理字段重挂）

- **背景**：`extract` 的状态保护会拦下「重抽后旧题对不上」的文档（43 篇），而核对显示未匹配的旧题多是
  答案区碎片，直接 `--allow-state-loss` 会连补答溯源与标签一起丢。
- **新增 `mianjing_kb/remap_state.py`**：两段式夹着 `extract` 用——`snapshot` 存旧题治理字段、
  `apply` 把旧值按文本匹配挂回新题。匹配优先级 `hash`(1.0) > `contain`(0.95，短串 ≥8 字且 ≥长串 1/4) >
  `ratio`(默认 ≥0.86)，同文档内 1:1 贪心认领；**只补空不覆盖**，答案仅在新答案为空且旧答案带
  `answer_source/answer_model` 时整组搬回。
- 本工具**不替代**状态保护：要不要丢状态仍由 `extract --allow-state-loss` 显式决定，它只负责事后的字段补挂与出报告。
- 新增 `tests/test_remap_state.py` 6 条用例；`docs/33` 代码地图补 `remap_state` 行；实落与数据见 `docs/66`。

## 2026-12-10（md↔源映射断裂修复：G1/G2 互斥）

- **背景**：重建检索库时发现 84 条 md 因「同 stem 多候选 + 产物字节与候选源都不一致」被 `mdmap` 判成孤儿
  （`unresolved_kept_orphan`）→ `doc_contents.doc_hash=NULL` → G2 判 md 0 题；若把这些 md 排除出 `doc_contents`，
  G1 又判对应源 `has_doc_contents=N`——两道硬门互斥、永远无解。
- **`mdmap` 增台账证据裁决**：字节对不上时，若恰有一个候选源在 `document_products` 已声明该 `md_rel`
  （上一轮 extract 认定过），就归属它（规则 `product_row_match`）；多个候选都声明过则仍留孤儿，不猜。
- **`build_db` 排除退役源产物**：退役源（superseded/rejected）产物的孤儿 md 不进 `doc_contents`
  （与 `extract._orphan_owned_by_retired_source` 同口径，防隔离/废弃件以 md-mirror 复活）；排除后 G2 改判
  `md_not_in_db`，由 `skip_log` 豁免。
- 生产实测：未决冲突 84 → 18；`orphans` 158 → 92、`by_doc` 1231 → 1297；临时影子库复算 G1/G2/G5 全 PASS。
- 口径同步 `docs/27` P0-1 映射方式、`docs/33` mdmap 行；新增 3 条回归用例。

## 2026-12-10（第 3 批 M8/M9 + 第 2 批 M14）

- **M9 迁移体指纹**：`schema_version` 增 `checksum` 列（迁移函数源码 sha256 前 16 位）；`_apply_one` 落库时记录，
  `_apply_migrations` 发现"体变了但版本号没升"直接 `RuntimeError`（老库不会重跑，代码与库会静默分叉）。
  历史版本 checksum 留 NULL——回填当前指纹会给"未漂移"的假保证。
- **M8 只在缺版本时进写锁**：`_apply_migrations` 先只读查 `schema_version`，已应用且指纹一致就跳过，
  不再每次开库对 20 个迁移各抢一次 `BEGIN IMMEDIATE`（加剧"refresh 持锁期间 intake 拿不到锁"）。
- **M14 失败题重试上限**：新增迁移 021 `llm_attempts(qid, phase, attempts, last_error, updated_at)`；
  `run_batch` / `run_review` 失败记一次、成功清零；`--max-attempts`（默认 3，0=不限）达上限的题重跑不再提交，
  返回 `skipped_attempts_exhausted`。口径：原建议放 `labels_staging` 列，但失败题成功前没有 staging 行，故用独立表。
- 口径同步 `docs/33`（迁移 `001–021` + checksum）、`docs/22`（迁移范围）；新增 6 条回归用例。

## 2026-12-10（第 2 批续：M18 / M19）

- **M18**：`purge --rmdirs` 的上溯清理抽成 `_rmdir_emptied(emptied, roots)`，每层先查 `paths.is_link()`，
  遇 junction/软链立即停手（旧实现只判"在 `--roots` 内 + 目录为空"，扫描后被换成链接的父目录会让
  `listdir`/`rmdir` 作用在别处）。删除主链路五重复验不变。新增 2 条用例（链接守卫拦下 / 普通空壳照清）。
- **M19 复核完成、暂不收口**：9 个 `safe_join` 调用点里 `gate.py` 实际已由 `hashing.sha256_file` 走 `open_verified`；
  其余 8 处把路径交给外部进程/库（PDF/docx 转换器、PaddleOCR 子进程、copy）或仅 stat，`open_verified` 无法在不改造
  这些接口的前提下注入；真正收口需 Windows 句柄级 no-follow 原语（`docs/63` #64），按 `docs/63` §8.5 单独排期。

## 2026-12-10（第 2 批续：M26 / M4）

- **M26 G7 判据改锚点**：`verify_ledger.g7_docs` 改为委托 `doc_audit.check_repo()`（单一来源），问题以
  `doc_audit:<kind>` 带进 G7；README 三个锚点判据保留（锚点存在时才生效）。口径同步 `docs/32` §2、`docs/15` §2。
- **M4 `qsalvage` 同步 `label_facts`**：split 把事实行迁到新 `q_norm_hash`（刷新 `normalizer_version` /
  `q_norm_sample`；目标 hash 已有事实行时保留目标、删旧孤儿并计数）；retire 在无其他题引用该内容键时清理孤儿。
  返回 JSON 新增 `label_facts_moved` / `label_facts_conflict_dropped` / `label_facts_orphan_removed`。
- 新增/改写 4 条回归用例。

## 2026-12-10（S4 拍板）

- **S4 拍板落地**（`docs/64` §2）：G4 向量内容抽样**有意不做**（需重算向量、依赖 embedding 模型，
  成本与收益不匹配；G4 已有 qid 集 + vec0 元数据逐行校验）。
- `verify_ledger.g1_coverage` 新增**只读诊断**（判据不变）：`stem_fallback_docs`（走同名族兜底的文档数）、
  `stem_borrowed_doc` / `stem_borrowed_pass`（同名多源下自身无 `doc_contents`、靠同名族的 md 才算已覆盖的文档数，
  后者是"借用且还通过"的最危险情形）与 `stem_borrowed_samples`（前 10 条样例）。
  生产上先只读跑 `kb verify` 看这三个计数，再决定是否把 G1 改成纯按身份校验。
- 新增 1 条回归用例（同名不同源 → `stem_borrowed_doc=1`、`stem_borrowed_pass=0`、G1 仍 FAIL）。

## 2026-12-10（第 2 批部分）

- **评审第 2 批（部分）修复**（明细见 `docs/64` §4.1）：
  - `chunk_regress.resolve_text` 改走 `kb/textio.read_text_info`（utf-8-sig → gb18030 → utf-8 replace），
    与生产链路同一解码顺序；内容指纹仍按原始字节算。
  - `chunker` 同题去重「新答案不长于旧答案（子串）」分支补进 `dedup_dropped` 诊断（不改切题结果）。
  - `clean_qtext` 新增 `q_norm` 复现护栏：清洗后 `normalize(q_text) != q_norm` 的行默认拒写并列出
    （`invariant_blocked` / `blocked_examples`），`--allow-invariant-break` 显式授权；无 `q_norm` 列的库自适应。
  - `batch_label --dry-run` 不再建目录、不写 failed/trace/skipped sidecar 与 failed CSV，改为返回
    `sidecars_written=False` + `failed_preview`。
  - `batch_label` 复核解析失败的诊断改为带模型原文（脱敏后截断），不再恒为 `None`。
  - 新增 5 条回归用例（gb18030 解码、子串答案丢弃、clean_qtext 护栏两条、dry-run 零 sidecar、复核诊断带原文）。

## 2026-12-10

- **全项目方案 + 代码评审第 1 批修复**（评审全文见 `docs/64`，待办台账 T45）：
  - **门禁口径**：`verify_ledger` 新增 `ENFORCED_GATES`（与 `refresh.REQUIRED_GATES` 同源，测试断言一致）与
    `blocking_gates()`——强制硬门（G1–G5、G8）的 **FAIL 与 SKIP** 都决定 `verdict`/退出码（此前 SKIP 报 PASS）；
    报告新增 `blocking` / `hard_skip` 字段。G6/G6b 不拦切换，其 SKIP 仍是正常态。
  - **封闭词表 fail-closed**：`kb/vocab.py` 新增 `require_topic_vocab()`；`batch_label` 写路径空词表拒跑（退出码 2）；
    G6 词表不可用 → FAIL（`vocab_unavailable`），不再退回 questions 分布给 PASS/WARN。
  - **`extract` 写前热备份**：写锁内首次写前 `db.backup_db()`，备份路径进 JSON 输出（`"backup"`），新增 `--no-backup`。
  - **`--allow-empty-overwrite` 不再隐式放行状态损失**：0 题覆盖只删题行，补答溯源/治理字段/`label_facts` 仍需 `--allow-state-loss`。
  - **审计退出码**：`canonical_audit` 按 `pairs_member_below_anchor` 返回 0/1（此前恒 0）。
  - **子进程编码**：`rehearse_migrate`、`verify_ledger._collect_tests` 补 `encoding="utf-8", errors="replace"`；
    测试里 `cmd mklink` 同步，消掉 3 条 `PytestUnhandledThreadExceptionWarning`。
  - **占位符路径拒开**：`db.connect()` 遇到含 `<`/`>` 的库路径直接 `RuntimeError`（不 mkdir、不建空库、不跑迁移）。
  - **LLM 出口与预算**：回环端点改走无代理 opener（`_OPENER_NOPROXY`）；`chat()` 成功返回带 `failed_attempts`、
    重试耗尽的异常带 `attempts`，`batch_label` 按本轮平均用量（或保守常量）补账并输出 `unaccounted_attempts`；
    `--budget` 默认改 `None`（远程端点由 `require_remote_budget` 拒跑），两处批量入口的 `ConfigError` 改为干净 JSON。
  - **CI 与基线护栏**：`ci.yml` 增加 `python -m mianjing_kb.doc_audit`；`chunk_regress --make` 必须配 `--force`；
    新增基线完整性测试（`docs.txt` ↔ `baseline.json` 对齐、每篇带 `md_hash` 与单调计量键）。
  - 新增/改写回归用例 20 条；口径同步 `docs/32` §2、`docs/15` §2、`README.md`。

## 2026-12-06

- **chunker 三类缺陷修复（只读定位 → 落地）**：定位报告与方案见仓库外
  `mianjing-kb-chunker三类缺陷定位与修复方案-2026-12-06.md`。三类缺陷：
  - **类1 选择题选项块丢失 + 退化零长 span（真 bug，已修）**：裸题号分支（`33.` 单独一行）
    会把**下一行 j** 登记为块起点，循环走到第 j 行时"独立问句行"分支对同一行**再 append 一次**
    → 组装时首条 bound 的 `end_line` 等于自身 → `source_span` 退化为零长、`a_text` 为空；
    同时 `_toc_ghost_answer` 的"1–6 个短行、无句读"判据**正好命中 A/B/C/D 选项块**，
    同题去重 `elif new_ghost and not old_ghost: continue` 把**带选项的那条**丢掉，
    被丢弃的 item 又不进 leftovers → 选项文本静默消失、coverage 与 note 都看不见。
    - 修复：① 组装前按行去重 bounds（同 line 只保留先登记的那条，带 qid），裸题号分支
      补做 `_trim_question_text`（原先由第二次 append 负责）；② `_toc_ghost_answer`
      排除选项块（新增 `RE_OPTION_LINE` / `RE_OPTION_INLINE` / `_looks_option_answer`，
      行首必须是**独立** A–F 标记且其后不接 ASCII 字母数字，避免 `ArrayList` / `BIO` /
      `AQS` / `CMS收集器` 这类术语行假阳性）；③ 出口兜底：零长 span 的 item 不产题；
      ④ 去重丢弃记进新诊断字段 `dedup_dropped`。
  - **类2 题干折行尾巴进答案（出口修复）**：`chunk_v2` 出口对"答案 ≤25 字且
    `_is_stem_continuation(q, a)` 认定为题干续段"的 item 把尾巴回接进题干（span 不变），
    不改 `chunk()` 的 blocks 语义。prev_q 以实词结尾的折行（如 `2e497960` 的
    `…在用户` + `体验上有什么异同`）判据仍不认，属已知局限，未放宽判据。
  - **类3 编号陈述行不成题 + 硬边界（只做诊断，不改切题）**：`_match_question` 命中却
    没成题的编号行透出为 `unrecognized_numbered`（lines/chars）。放宽编号行成题历史上已被
    消融否决（弱题 3216→7838、答案正文丢 10.6 万字），本次不动切题结果。
  - **验证**：`chunk_regress --check` PASS（24 篇回归集题数 10480 与基线一致，弱题 / probe /
    `answer_head_dropped` / `a_bleed` 均未增加，`structure_loss` 0）；全量 pytest 通过
    （`tests/test_xlsx_budget.py` 与 `tests/test_script_paths.py` 因本机缺 `openpyxl` 未跑）。
  - **全库只读 dry-run（1225 篇，同口径 before=53d31ac / after=工作区）**：题数 52939 不变、
    空答案 9139 → 9130、弱题 3459 → 3458、答案总字数 +1089、**退化 span 23 → 0**、
    未归属选项行 1017 → 935、**完全未归属选项块 217 → 198（64 篇 → 55 篇）**、
    未识别正文 / 块前代码 leftover 字数不变；新增可观测项：去重丢弃 1359 条、
    编号行未成题 59527 行 / 2088853 字。生产库全程只读，未重抽、未写入。
  - 新增 `tests/test_chunker_defect_fixes.py`（8 项）；`tests/test_chunker.py` 的空输入
    返回形状补 `unrecognized_numbered` 键。


- **切题回归门禁补判据（P1）**：`chunk_regress` 的计量从五项扩到六项，新增 `a_bleed`
  （答案区里"非空行前置"的问句/编号问句行 = 疑似下一题题干被吞），判据直接复用
  `chunk_diag.bleed_lines`，门禁与诊断不再两套口径。
  - `probe`（未归属区块）从"只记录"改为与弱题、`answer_head_dropped` 同口径：**只许减不许增**；
    `a_bleed` 同样只许减不许增。
  - 新增 `features()`：把每篇的形态特征（代码围栏数、表格行数、最长答案字数、≥1000 字答案数、
    无题号题占比）落进基线，只记录不判定，用来回答"长答案 / 多代码块 / 无题号纯问答是否被
    回归集覆盖"。
  - 新增 `--meta`（默认 `eval/chunk_regress/docs_meta.json`）：分层与重复对标注侧车，缺失或
    格式不对都不拦门禁；同书异版对（`541e8a8a` / `74976f50`，9 项计量完全相同、库内题数同为
    763）按决定**标注保留**，不从清单移除。
  - 门禁口径未变：20 篇固定集题数 9791 / 生产链路 9296、空答案 1470 / 1431、弱题 462 / 802、
    probe 28 / 10、答案吞行 206 / 300、`structure_loss` 0；新增 `a_bleed` 4 / 4 需重建基线后入判。

- **消融入口补齐（P1）**：`chunk_diag ablate` 从 9 条规则扩到 15 条，补上阶段 2 之后新增、
  此前无法单独量化的规则：判断词表、答案首行保护、答案二次切分、题干续行回接、续行判定、
  同题去重。
  - `chunker` 增加模块级惰性开关 `_DEDUP_ENABLED`（恒 `True`），仅供消融临时关闭同题去重，
    生产路径行为不变；`chunk_v2` 去重循环里加一个早退分支，未改动去重实现。
  - 消融仍是"临时替换成永不命中 + `finally` 还原"，新增用例校验 `_SAVED` 全部属性跑完还原。

- **回归集扩容 4 篇 + 基线重建（P1）**：原 20 篇缺长答案 / 多代码块 / 无题号纯问答 / 表格密集的
  显式覆盖，且前 6 篇占生产链路题量 79.9%、6 篇 9~14 题的目录噪声文档几乎无信息量。
  - `eval/chunk_regress/docs.txt` **只增不改**追加 4 篇：`fdb97d53`（无题号纯问答，无题号占比
    0.92）、`f890e271`（多代码块，围栏 1502）、`634b0acf`（长答案，最长答案 30575 字）、
    `039de87c`（表格密集，表格行 364）；`docs_meta.json` 同步补 `shape` 标注。
  - `no_qnum_ratio` 修正：原先对 `chunk_v2` 出口的 `q` 判题号，而出口题干已剥掉题号前缀，
    25 篇候选实测全为 1.00；改为按 item span 的第一个非空原文行判定（行内粘连题号按无题号计）。
  - 基线重建（单独提交）：题数 9791 → **10480**（+689）、空答案 1470 → **1525**（+55）、
    弱题 462 → **505**（+43）；生产链路题数 9296 → **9764**（+468）、空答案 1431 → **1451**
    （+20）、弱题 802 → **824**（+22）。增量与 4 篇新样本各自计量之和逐项相等（题 102+303+153+131
    = 689、空答案 7+31+12+5 = 55、弱题 1+13+16+13 = 43），**原有 20 篇指标完全未变**，
    不是规则回归。新增判据入基线：`a_bleed` 5 / 5、`probe` 38 / 20、答案吞行 217 / 308。
  - 重建后 `chunk_regress --check` **PASS**（`missing` 0、`structure_loss` 0）。

- **扣除区盲区显式计数（P2-1）**：`coverage` 对"被水印/页码/目录规则扣掉的行"是盲的
  （既不进 item，又从分母剔除），`leftovers` 也只统计 `why=未识别正文`。
  - `chunk_v2` 新增 `deduct_suspect`：按行统计 `inside_items`（落在 item span 内）与
    `adjacent_items`（不落 item 内但紧邻边界前后 2 行，最可能是上一题答案尾部或下一题题干被吞）。
  - `eval_cluster md_stats` 透出 `deduct_suspect_inside_lines` / `_adjacent_lines` / `_docs`。
  - 只计数不改切题结果：门禁六项指标与 `structure_loss` 全部不变。

- **只读保证从约定改为实测（P2-2）**：`MJKB_CHUNK_DIAG_STRICT_READONLY` 原本是 `pass` 空壳。
  现在 `open_ro()` 在该环境变量下会实测连接写不进去：事务内建探测表，只读连接必须抛
  `attempt to write a readonly database`，可写连接则建表后立刻 `ROLLBACK`（DDL 事务性，不留痕）
  并 fatal 退出。实测 `BEGIN IMMEDIATE` 在只读连接上也会成功，不能当探针，故未采用。

## 2026-12-05

- **P2 局部收口：`safe_join` 之后的 TOCTOU 窗口**：此前 `safe_join()` 只返回校验过的路径快照，
  `intake.iter_files` 连返回值都没用，后续 `stat`/哈希仍按原始路径访问——校验与使用之间路径
  可被换成链接或另一对象。
  - 新增 `paths.open_verified(path, *, root=None, expected=None, mode="rb")`：打开后 `fstat`
    与路径当前 `stat` 的 `(dev, ino)` 比对；给了 `root` 再复检 resolve 边界；给了 `expected`
    （`paths.stat_key` 快照）再逐字段比对。三条任一不满足即抛 `UnsafePath`。
  - `kb/hashing.py` 的 `sha256_file` / `sha256_file_sized` 改为经 `open_verified` 读取，
    intake 指纹与全库哈希口径一并覆盖；`intake.iter_files` 改用 `safe_join` 的返回值做后续
    stat，消除"校验 A、使用 B"。
  - 顺带修掉一处因别名导入放大的既有隐患：`from kb import hashing` 会二次执行模块，相对导入
    `from .paths` 会把 `kb.paths` 加载成第二个实例（`UnsafePath` 变成两个类，`except` /
    `pytest.raises` 全部失配）；改为绝对导入固定到 `mianjing_kb.kb.paths`。
  - 未做：Windows `CreateFileW` + `FILE_FLAG_OPEN_REPARSE_POINT` 的句柄级 no-follow
    （docs/63 #64）。当前是"打开后复核"，仍是校验与打开之间的极窄窗口。
  - 新增 5 条回归用例（`tests/test_paths.py`）。全量 1355 passed / 2 skipped / 6 xfailed。

- **P1 费用保护闭环（外部 review 复核后修复，提交 `934396f`、`3bede7f`）**：远程 LLM 的
  `--budget` 在 `batch_label` 与 `pilot` 两处存在绕过路径，本轮统一收口。
  - 统一守卫：新增 `llm_client.require_remote_budget(cfg, budget)`，以真实 `local_endpoint`
    判定（不看 `LLM_PROVIDER`），远程端点必须"有限非负价格且至少一项 > 0"+"有限且 > 0 的预算"。
    `batch_label.run_batch` / `run_review`、`answer_backfill.run`（含 dry-run 预览）/ `main`、
    `scripts/pilot_answer_backfill.py` 全部接入；`--offline` 规则打标显式 `local_endpoint=True`。
    修掉 `LLM_PROVIDER=local` + 远程 `LLM_BASE` + 零价时 cost 恒 0、`--budget` 永不触发的缺口
    （此前只有 `answer_backfill.main` 有独立校验，口径分叉）。
  - NaN/Inf 收口：`_parse_price` / `_parse_positive_float` 增加 `math.isfinite`
    （`nan` / `inf` / `-inf` / `1e9999` 全部拒绝）；`--budget` 在 `batch_label` /
    `answer_backfill` / `pilot` 的 argparse 层拒绝非有限值。修掉 `nan` 参与比较恒 False
    导致费用熔断静默失效的问题。
  - pilot 脚本：配置解析前移到连库之前（远程零价/缺预算在建库前拒跑，不发任何请求），
    新增可选 `--budget`，按 usage 累计、超限停发，`meta` 输出 `est_cost_yuan` / `budget_stopped`。
  - 新增 37 条回归用例（`test_llm_client` / `test_batch_label` / `test_answer_backfill` /
    `test_pilot_answer_backfill`）。全量 1350 passed / 2 skipped / 6 xfailed。
  - 未处置（P2）：Wheel 安装缺 meta 资源、`safe_join` 之后的 TOCTOU 窗口、Linux 测试覆盖。

- **第七轮切题审查 B3 落地**（抽取身份口径统一 + 静默丢弃留痕）：
  - B3-1 身份口径统一为"可由 `q_text` 复现"（`extract.py` / `qsalvage.py` /
    `kb/config.py`）：`q_norm` 原按 chunker 原串算，题号（`9：`、`**81、`）留在身份里；
    而 `qsalvage._identity`（docstring 自称"按 extract 同口径"）与
    `migrate_norm._plan_questions` 只有已清洗的 `q_text`，只能按清洗后重算。实测 51521 题里
    316 题（0.61%）两侧 hash 分叉，跨文档同题去重与 `label_facts` 重挂落空。改为
    `normalize(clean_question_text(raw_q))`，`NORMALIZER_VERSION` 升 `nfkc-clean-v3`。
    另实测 `clean_question_text` 对已清洗文本幂等（19015 行 0 例外），所以两侧严格等价。
  - B3-2 `label_facts` 的 NULL 不再抹掉已继承的治理值（`extract.py`）：`difficulty` / `tags`
    原直接覆盖，`label_facts` 里该 hash 只补了 topic/qtype 时会把题目上已有的值抹成 NULL；
    改为 COALESCE，与 `batch_label` 自己的 UPDATE 同口径。
  - B3-3 静默丢弃与截断留痕（`extract.py`）：`q_norm` 不再截断到 500 字符——hash 按完整串算、
    落库截断后 `q_norm` 再也复现不出 `q_norm_hash`（实测 9 题，qsalvage / migrate_norm /
    审计全部失配）；新增 `extract_doc_audit()` 返回 `dropped_short_norm` /
    `dropped_dup_qkey` / `truncated_q` / `truncated_a`（实测全量 613 / 1572 / 0 / 75），
    `main()` JSON 一并输出。`extract_doc_status` / `extract_doc` 出参不变。
  - **生产库迁移（未执行，需人工确认）**：`python -m mianjing_kb.migrate_norm --db <生产库>`
    先出 old→new 快照核对，`--apply` 同事务改 `questions` + `label_facts`（自动 `db.backup_db`，
    被删题写入快照 `dropped_pairs`），之后必须重建 canonical。回滚用快照 + 备份库。
  - **B6 落地：题单 run 与"答案里的编号列表"改用文档级判别**（`chunker.py`）。缺口是真的：
    `chunk_v2` 对 `4.1.0 / 4.1.1 / 4.1.2 …` 这类层级编号题单只切出第一题，后续行降级成
    "章节标题"进 leftovers；单级 `1. / 2.` 的后续行被吸进上一题答案且 coverage 仍报满。
    实测 1424 篇语料 216 篇切 0 题（其中 77 篇 `split_qa` 能切出 442 题，腾讯篇/华为篇/
    京东篇整篇丢失），生产库 1515 篇里 168 篇 status=processed 却 0 题。
    - 判别方案：新增 `_is_question_list_doc(lines)`——整篇编号行 ≥5、其中自然语言题干
      （长度 ≥4 且非 `_is_codeish`）≥5 条且占比 ≥50%、题号在编号行上重启的比例 ≤20%、
      "编号行之后带答案正文"的比例 ≤20%，四者同时满足才算题单文档。行级仍要求
      `_no_answer_body_between`（上一题之后无答案正文，回扫窗口 400 行防 O(n²)）+
      `_is_qlist_line`（排除代码行与行内层级题号）。层级分支新增 `_hier_glued_bodies()`
      拆紧贴粘连的层级题号（S4 的 `RE_INLINE_HIER` 前置断言要求编号前不是汉字，漏掉这一形态），
      并对 `RE_GLUED` 单级粘连行让路；平级分支复用 R9 `_glued_parts()` 拆分，且跳过
      `md_num_heading` / `answer_label` / `_is_section_title`，不绕过既有答案小节判定。
    - 前两版行级方案已被实测否决并回退：宽版（题单 run 内任意编号行成题）全量 A/B 为题数
      51825→59025（+7200），**弱题 3216→7838（6.2%→13.3%）、答案正文净丢 105931 字、15 篇题数
      反而下降**；窄版（只放行 `_heading_questionish`/`_has_question_intent`/`_is_qline` 命中的行）
      打破 `test_answer_list_after_title_question_is_not_questions` 与
      `test_dev_ocr_numbered_code_recovers_three_real_prompts` 两条既有结构测试。
    - 本版全量 A/B（1434 篇）：题数 51825→52307（**+482，66 篇净增、0 篇丢题**），弱题
      3216→3410，空答案 8612→9157，答案字数 34487031→34474439。抽样核对：coverage
      0.9012→0.9066 / 0.8424→0.9934 / 0.9941→0.9941，leftovers 基本不增——答案字数下降来自
      "原先被当成答案的题目行归位成题干"，不是正文丢失。弱题增长集中在原本 0~几题的题单文档
      （`自我介绍`/`线程的状态` 这类无问号真题），非答案要点被误提。
    - 提交前独立复审追补（4 条）：①`_is_answer_prose` 把"编号答案要点"排除在答案正文之外，
      导致"题 + 编号要点"文档闸门误开、要点被提成题——加题号重启比例判据后实测
      `1. 主从复制：从节点异步复制…` 这类形态闸门关闭；②层级题干紧贴粘连后续层级题号时整行
      成一题、丢一题——补 `_hier_glued_bodies()`；③平级分支绕过 `md_num_heading` /
      `answer_label` / `_is_section_title`，`## 3. 知识点汇总` 被提成题——加显式跳过；
      ④`_no_answer_body_between` 最坏 O(n²)——加 400 行回扫窗口。复审后指标全面收敛
      （弱题 +311→+194、答案字数 −20007→−12592、净增题 +593→+482）。
    - 新增 13 条回归用例（`tests/test_chunker_stability_fixes.py`）：闸门关闭时红 6 条，
      闸门恒真时红 4 条，双向都能咬住。
  - 全量 pytest 通过、ruff 通过、`chunk_regress --check` 通过（题 9880 / 空答案 1494 / 弱题 465；
    生产链路 9294 / 1400 / 805，structure_loss 0）、privacy_scan 0 命中（331 文件）。

- **第七轮切题审查 B1+B2 落地**（切题准确性/稳定性 + 门禁对齐生产）：
  - B2 切题器稳定性（`chunker.py`）：未闭合围栏不再吞掉其后所有题（奇数个 ``` 时最后一个
    视为未闭合开围栏，其后行不进代码态）；`_is_coding_doc` 排除"编程题+八股"混合标题；
    新增 `_is_wrapped_tail()` 硬换行残句守卫（句号出现在疑问词之前且非问号收尾，全量命中
    43 条全是答案正文、0 真题）；`classify_qtype` 的 HR/项目规则收紧为需人称限定
    （`Redis 和 Memcached 的优缺点` 由 HR 改判八股）。新增 `tests/test_chunker_stability_fixes.py`。
  - **驳回一项修复**：章节标题当答案区硬边界（`section_hard_lines`）。三轮全量消融
    （1370 篇）分别为 26 / 20 / 0 条答案变空，最后一版仍在 `85ceb5b7047bcac1` 切掉
    644/1768/546 字真答案正文——`面试官心理分析 → 面试题剖析` 是该语料主流体裁，
    章节标题正是答案正文起点。已回退并留回归测试守住现状。
  - **驳回一项修复**：`exam_mode` 加选项行密度条件——实测让 4 篇长题库丢掉 182 道真题。
  - B1 门禁对齐生产（`chunk_regress.py`）：基线原只量原始 md，而生产走
    `extract.text_of() → chunk_v2()`；20 篇上两者差数百题，生产链路弱题 805 而门禁只报 465。
    改为双口径计量（`prod_*` 四项）+ `structure_loss`（原始 md 有题、生产链路 0 题，
    docs/16 G2-b）无条件 FAIL、`--make` 拒绝基线化；基线已带 `md_hash` 重建。
    `chunk_diag regress-diff` 丢题/新增弱题改退出码 1。`chunk_regress` / `chunk_diag` 仍只读。

- **第七轮切题审查 B4 落地**（cluster 删除闸门取题口径对齐生产 + 两项非缺陷核销）：
  - **B4-a 取题口径对齐**（`cluster.py`）：`collect_questions` 原走 `question_freq.split_qa`
    + `clean_question` + 硬编码 80 字符下限，而生产入库走 `extract.text_of` →
    `chunker.chunk_v2` → `clean_question_text` + `config.TEXT_MIN_CHARS=100`。cluster 是 99 区
    **删除闸门**（判 `strong` 即删文件），判定建立在与落库不同的题集上不安全。改为与
    `extract._rows_from_text` 在**单件切题层面**逐条对齐：同一条
    `text_of → chunk_v2 → clean_question_text → normalize`，
    按归一题干去重（保留答案最长的一条、并列取先出现的 seq）、按 seq 排序、按
    `extract.Q_TEXT_MAX` / `extract.A_TEXT_MAX` 截断且去重比较截断后长度，
    最小可见字符单源取 `config.TEXT_MIN_CHARS`；
    抽取失败（`text_of` 返回 `None`）**不写缓存**、下一轮重试，避免 Word COM 一次失败被 `[]`
    永久钉死；`collect_questions` 出参新增 `doc_stats`（逐件 `text_chars` / `q_chars` / `n_q`，
    用于逐件文本覆盖率，不能只看全局）。`CACHE_VERSION` 升 `v3-2026-12-05-prod`。
    顺带清掉 `re` 与 `question_freq.extract` 两个失效导入（ruff F401），`split_qa` docstring
    标注 DEPRECATED（`mianjing_kb` 内已无生产调用方，只剩 `split_questions` 与单测这条对照路径）。
  - **全量 A/B（2855 件，隔离临时 build dir、真实库只读）**：旧 `pool_questions 48674` /
    `q99_questions 108` / `answer_coverage 0.0515` / `direct_strong_pairs 763` /
    `answer_conflicts 0` / verdict99 `{none:2, manual:1}`；新 `pool_questions 91428` /
    `q99_questions 149` / `answer_coverage 0.8189` / `direct_strong_pairs 50` /
    `answer_conflicts 172` / verdict99 `{manual:3}`。**99 区 3 件无一变成 `strong`——实测零新增删除**；
    答案覆盖 5%→82% 意味着跨库答案覆盖安全网从失效变为实际生效（冲突判定 0→172 条）。
    注意这不等于"每条判据都变严"：`text_coverage` 与 `no_answers` 两条在新口径下变松
    （见下"阈值标定状态"），整体结论只由"实测零新增删除"支撑。
  - **阈值标定状态**：`MIN_MATCH_RATIO=0.90` / `MIN_TEXT_COVERAGE=0.10` / `ANSWER_AGREE=0.45`
    本批未改值，但标定基础已变，**下一批必须重新标定**：
    - `MIN_TEXT_COVERAGE=0.10` **变松**：分子从"带 120 字符硬上限、不去重的 `clean_question`"
      变成"去重后、不截断的 `clean_question_text`"，分母只从 `read_text()` 换成 `text_of()`；
      池内 md/txt 抽 400 件实测低于 0.10 的件数 331→281。当前 3 件 99 区文件的 text_coverage
      是 0.0064 / 0.0058 / 0.0001。**更正**：它不是这三件的唯一否决项——每件另有 4~6 条独立
      理由（`match_ratio 0.00/0.10`、`unmatched_distinct 85/57/1`、`answer_conflicts`、
      `pool_status_invalid 42`、`pending`），放宽到 0 三件仍全 `manual`，闸门不会因此失守。
    - `MIN_MATCH_RATIO` 的两条判据（`match_ratio` / `distinct_match_ratio`）已退化为同一条：
      `collect_questions` 逐件按归一题干去重后 `total == distinct_questions` 恒成立。真正兜住
      #8 的是 `unmatched_distinct`（等价于"该件所有独特题必须 100% 命中"）。输出字段保留。
    - `ANSWER_AGREE=0.45` 用对称 Jaccard，不校验"池答案是否真包含 99 答案"；实测 99 答案多出
      约 35 字符独有内容仍判 `strong`。口径对齐前答案覆盖只有 5%（`if not ans99` 直接放行），
      这条分支基本走不到，现在它是主路径 → **已由 B4-d 补包含率判据**（见下）。
    - 3 件 99 区文件各自同时踩中多条独立否决理由，无一接近 `strong`，没有可供标定的正样本。
  - **B4-b 核销为非缺陷**：`q_norm_hash != sha256(q_norm)[:16]` 在 19015 行中 0 例、0 个哈希
    碰撞组、0 行落在 `len(q_norm)==500`——B3-3 取消截断后结构上已不可能发生。
  - **B4-c 核销为非缺陷**：穷举 11197 条 distinct `q_norm` / 1259 条短题，
    `J>=0.92` 且触发 `short_latin_conflict` 的配对 **0 组**；0.875~0.9167 区间的 8 组（4 组唯一）
    落 `pending`→`manual`，不产生删除。
  - `v2.0-JavaGuide面试突击版.md` 题数 108→1 **不是回归**：该文件源内容本身已损坏
    （GBK→UTF-8 有损转换，正文烤进大量 U+FFFD），`chunk_v2` 把其中 199,695 字符判为目录行
    扣除、只认 4 条 item 是对坏文件的正确行为；旧口径那 108 题是从乱码里硬切出来的垃圾题，
    生产链路从未入库。新口径 verdict 为 `manual`，等人工处理。
  - **提交前独立复审返工**（两份只读复审，结论一致"需修改后提交"）：
    - 口径分叉 4 处（复审实测）：cluster 缺 `q_text[:2000]` / `a_text[:20000]` 截断、去重比较
      未截断长度、输出按 dict 插入序而非 seq 序。已修：截断上限提为 `extract.Q_TEXT_MAX` /
      `extract.A_TEXT_MAX` 单源常量（extract 与 cluster 共用），去重改比截断后长度，最终按 seq
      排序；`stats["questions"]` 改为去重后计数（与生产 `n_q` 同口径）。
      **返工后实测**：真实语料随机 300 件 md/txt、15396 题，cluster 的
      `(q_norm, q_text, normalize(a_text))` 序列与 `extract._rows_from_text` 逐条全等，
      **0 件不一致**。
    - `chunk_v2` 裸调无保护 → 加逐件 try/except，与生产 `_run` 的逐件隔离对称（单件切题异常
      不再终止整轮、不产出结果文件）。
    - 缓存读路径：`questions` 元素不是 `[q, a, seq]` 时按未命中重新抽取（静默跳过残缺条目会
      少算题，可能让 `unmatched_distinct` 归零而误开闸门）；`TextCache.get` 在 OSError 分支
      返回的假键会让调用方 `put(False, …)` 污染缓存文件，已改为不写。
    - `test_short_meaningful_answer_conflict_is_manual` 原夹具池侧无答案，`_pool_answer_covers`
      在 `if not anspool` 就返回 False，**#12 短答案分支实际零覆盖**——夹具改为池侧给非空且不含
      99 短答的答案，并新增 `test_pool_answer_covers_short_answer_branch` 直接盯住该分支。
    - `tests/test_cluster_prod_parity.py` 由 8 条扩到 14 条：新增顺序 / 答案截断 / 截断后平局 /
      题干截断四条分叉回归（用真正超阈值的夹具），短文档测试改为钉住 `extract.MIN_CHARS` 单源
      （正文落在 `[80, MIN_CHARS)` 区间，阈值回退到 80 即红），并 patch `CORPUS_ROOT` 让
      `doc_stats` 键稳定。返工前实现下实测 5 条红、2 条分别锁口径迁移与 `MIN_CHARS` 单源。
    - 文档修正：`cluster.py` 缓存键 docstring 补版本与内容 sha256、缓存版本注释改为"语义不兼容"
      （值结构由 `[q,a]` 变 `[q,a,seq]`）；`question_freq.py` 的 DEPRECATED 说明改为"入库与删除
      闸门不再调用，模块自带 CLI 统计路径仍在用"，并把该 CLI 硬编码的 `< 80` 统一到
      `config.TEXT_MIN_CHARS`；`docs/15` §2.4 补"两条判据已退化"与阈值标定状态；`docs/32` 补
      对齐边界。
  - **B4-d 落地：删除方向补答案包含率判据**（`cluster.py`）：
    - 缺口是真的：`_pool_answer_covers` 长答案分支只有对称 Jaccard。夹具实测池答案 40 字、
      99 答案 = 池答案 + 约 35 字独有内容时，Jaccard 仍 ≥ 0.45 → 端到端 `verdict99={"strong":1}`、
      `answer_conflicts=0`，**会删掉带独有答案内容的件**。新增 `ANSWER_CONTAIN=0.80` 与
      `_answer_containment()`（`|grams(ans99)∩grams(anspool)| / |grams(ans99)|`），长答案分支改为
      `jaccard >= ANSWER_AGREE and containment >= ANSWER_CONTAIN`——AND，只收紧不放宽
      （containment ≥ Jaccard 恒成立，新判据只在 J∈[0.45,0.80) 区间生效）。短答案分支未改。
    - **阈值 0.80 没有真实语料支撑，标定尝试失败**：带真实库全量跑，99↔池"当前判为覆盖"的直接
      配对只有 46 对，包含率 min=0.4874 / p25=0.6667 / p50=0.7132 / p75=0.8294 / max=1.0。
      逐条人工核对全部 36 对 `cont<0.85`：**全是同一份 JavaGuide 文档的不同乱码版本**
      （99 区 v1.0/v2.0 ↔ 池内 v3.0/夜间模式，源文件 GBK→UTF-8 有损转换烤进大量 U+FFFD，
      `normalize()` 剥掉后只剩散落孤立汉字），差异是"乱码不一样"不是"内容不一样"。
      这批数据里包含率低 ≠ 内容丢失，不能当标定依据。0.80 取自干净文本夹具的一阶语义
      （完全相同 1.0 / 99 是池的子集 1.0 / 轻度改写 0.8571 / 多一句独有内容 0.6747）。
      **拿到不含乱码的 99↔池正负样本后必须重标定。**
    - **真实语料 A/B（判定增量 0）**：`verdict99` 前后都是 `{"manual": 3}`；`direct_strong_pairs`
      50→16、`answer_conflicts` 172→206（34 对由 strong 转冲突，正是上面那批乱码对）；
      `strong_pairs` / `pending_pairs` / `clusters_ge2_with_pool` 全未变。逐件：v1.1 pdf
      `answer_conflicts` 26→28；v1.0 md `matched` 6→2、`match_ratio` 0.10→0.03、
      `unmatched_distinct` 57→61；v2.0 md 无变化。三件本就各被 4~6 条独立理由挡住，
      增量全部落在已否决的件上。
    - 顺带核销两处文档与代码不符：`build_clusters` docstring 原称返回的 `conflicts`
      "只在 99 区判定时降级为 manual"，实为**死输出**（`main` 只读 `direct_pool_matches` 的逐题
      结论，该列表仅被 `tests/test_cluster.py` 的结构断言读取），且方向不可靠——池题索引在前、
      `check_answers` 按 `a<b` 调用，99↔池 对是反着比的（B4-d 引入非对称包含率后更明显）。
      修正方向需要给 `build_clusters` 传 `n_pool`，属签名变更，按重构铁律第 1 条未做；
      docstring 已改为如实描述并标注"接入判定前必须先修"。另一处是 `MIN_TEXT_COVERAGE`
      被写成"当前唯一有效否决项、放宽即失守"，实测不成立（见上"阈值标定状态"）。
  - **B4-d 提交前独立复审返工**（只读复审，代码层面无"必须修"）：
    - 必须修 1 条：CHANGELOG 仍写"待办 B4-d"与 `docs/15`/`docs/32` 已宣告落地自相矛盾——已同步。
    - 建议修 3 条已采纳 2 条：`_answer_containment` 的空集守卫是死分支（`grams` 只对空串返回空集，
      唯一调用点已保证 `len(ans99)>=8`），补注释说明为何返回 1.0 而非 0.0；新增
      `test_answer_contain_threshold_stays_inside_clean_text_bracket` 钉住阈值区间——原先两条测试
      只把阈值夹在 (0.6747, 0.8571] 的开区间里，静默改成 0.75 / 0.85 不会红。
    - 建议修 1 条未采纳（附理由）：`build_clusters` 反向 `conflicts` 的长分支零测试覆盖、且修正需
      给 `build_clusters` 传 `n_pool`（签名变更，撞重构铁律第 1 条）。它当前不参与判定，改方向
      反而会改动一个公开返回值的**内容**；已在 docstring 标注为"接入判定前必须先修"，并列入后续项。
    - 复审核销为非问题的项：方向未传反（`direct_pool_matches` 的 `i` 遍历 `range(n_pool, len)`、
      候选只收 `<n_pool`）；只收紧不放宽（containment ≥ Jaccard 恒成立）；"99 远短于池"
      （9 字 vs 65 字，cont=1.0 但 J=0.1311）改前改后同为冲突，无新增误拦；短/长 8 字分界是既有
      行为且偏向安全。
  - 新增/改写测试：`tests/test_cluster_prod_parity.py`（14 条）、`tests/test_cluster.py`
    （`test_repeated_blocks_cannot_pad_match_ratio` 的 `>= 0.9` 改 `== 0.5` 是收紧；
    `*30 → *40` 是修正夹具正文不足 100 字符；`test_short_meaningful_answer_conflict_is_manual`
    重写以恢复 #12 覆盖——均非放宽断言）。B4-d 新增 4 条：拒绝独有内容 / 接受子集与轻度改写 /
    端到端阻断 strong / 阈值区间钉子。实测把 `ANSWER_CONTAIN` 置 0 时前两条中的拒绝例与端到端
    例转红（`answer_conflicts: 0`、`verdict99: {"strong": 1}`），接受例保持绿。
  - **后续项（未做）**：`MIN_TEXT_COVERAGE` / `ANSWER_AGREE` / `ANSWER_CONTAIN` /
    `MIN_MATCH_RATIO` 用新口径重标定（`ANSWER_CONTAIN` 尤其缺真实样本）；池题集来源改走 `extract`
    单身份以消除源件与 md 产物双计；`TextCache` 按 `CACHE_VERSION` 前缀 prune 死键（生产缓存
    137 MB / 2850 条全是旧版本）；抽取失败时正式 `cluster_result.json` 不刷新、`status.py`
    读旧判定的问题（让消费方识别 `complete=false`）；`build_clusters` 的 `conflicts` 方向修正
    （需签名变更）；`docs/23` 的 `MIN_NORM=6` 属历史复核快照，不改。
  - 全量 pytest 通过（1303 passed / 5 skipped / 6 xfailed）、ruff 通过、`chunk_regress --check`
    通过（题 9880 / 空答案 1494 / 弱题 465；生产链路 9294 / 1400 / 805，structure_loss 0）、
    privacy_scan 0 命中（333 文件）、doc_audit 通过（67 份 docs）。

- **P2 收口 + LLM 截断检测**（2026-12-05，复审四条遗留 + 一处真实缺口）：
  - **截断检测（新增能力）**：`llm_client` 新增 `TRUNCATED_FINISH = {length, max_tokens,
    max_output_tokens}` 与 `is_truncated()`；`chat_json` 在截断时置 `truncated=True` 并
    **强制 `obj=None`**——宽松解析能从半截 JSON 里抢救出部分字段，照常校验会把缺字段结论当有效
    标签落库（`label_one` 的校验器还会给缺字段补默认值，产出"可信外观"的错标签）。
    打标与复核两个调用点改为先判 `truncated` 再判 `obj is None`，抛带 usage 的 RuntimeError
    （进 failed 队列可重试、计预算）；`answer_backfill` 的 `finish_reason == "length"` 改走
    `is_truncated()`，Anthropic/网关的 `max_tokens` / `max_output_tokens` 同样拒收。
  - **P2-1 `qcheck` 口径收口**：样本身份 `q_norm` 不再截断到 500（与 B3-3 后的 `extract.q_norm`
    同口径），读取侧新增 `_qnorm_matches()` 兼容旧样本的截断值，`--carry` 增加截断索引回退。
  - **P2-2 `chunk_regress` 假阳性**：`structure_loss` 增加 `prod_empty` 前置条件——`text_of`
    对低于 `TEXT_MIN_CHARS` 的件返回 `""`，生产同样判 `no_questions`，此前会被误判成
    "生产链路丢结构"并无条件 FAIL（回归集换短件即触发）。`prod_empty` 只计量不判定。
  - **P2-3 `extract.store` COALESCE 不对称**：`qtype` / `difficulty` 补 `NULLIF(...,'')`，
    空串占位与 NULL 同待遇，不再抹掉题目上已有的治理值（`topic` / `tags` 早已如此）。
  - **P2-4 文档**：README「快速上手」补 `chunk_regress --check` 与 `verify_ledger` 两条只读门禁命令
    （此前门禁说明只在 `docs/33`）。
  - 新增 8 条测试：截断三态（provider 变体 / JSON 截断强制失效 / stop 回归护栏）、打标与复核
    截断拒收、`answer_backfill` max_tokens 变体、`structure_loss` 短件不误报 + 真丢结构仍红、
    `qcheck` 完整长度与旧样本兼容、`store` 空占位不覆盖。

## 2026-12-03

- **全仓第六轮审查加固（新一轮 47 条，非 run-1 候选）**（`docs/63` §11）：
  对 HEAD `3af0be2` 的独立全仓审查，P0×3 / P1×10 / P2×17 / P3×14 另 3 条文档口径，
  按 6 批"先补红测试再修实现"全部处置，新增 56 条回归用例（4 个新测试文件 + 既有文件内 47 条）；
  ruff 通过、全量 pytest 通过（1255 收集）、privacy_scan 0 命中（327 文件）。
  - 门禁/隐私（R6-1/2/10/28/39）：staged 一律按 index blob 判定、超限不再静默跳过、
    补扫 .jsonl/.csv、手机号/UNC 规则加固；`eval/answer_baseline_v1.jsonl` 命中 2 行清洗后保留。
  - LLM 链路（R6-3/8/9/21/22/31/32）：run_review 失败计预算、llm_smoke 死循环、
    answer_backfill 在线必配 --budget + 截断答案按 llm_error 可重试、探针复用拒重定向与限读。
  - 核心管线（R6-4/5/11/12/14/15/16/43/44）：intake 后缀捷径与驳回件复活、safe_join 基准、
    gate LIKE 转义、build_db DDL+灌数同事务、review_cli --list 只读、依赖清单补 pymupdf4llm/pypdf。
  - 一致性（R6-6/7/13/17/18/19/20/41/42）：cluster md 见证、canonical known/别名、
    retire 向量删除带 sqlite-vec 且 topic 走 recompute_canonical、reconcile 按目录+文件名、
    migrate_norm 强制备份与冲突计数。
  - 工具脚本（R6-23/24/25/26/27/33/34/35/37）：backfill 备份禁删与原子日志、lazy_images 严格解码、
    ocr_merge 紧邻分隔线、parse_range 先钳位、qcheck 只读、demo 工作目录守卫。
  - 口径收口（R6-29/30/36/38/40/45）：eval coverage 统一 chunk_v2、golden 空 recall exit 2、
    status"答案状态"行名、config 显式环境变量 fail-fast、补录 ps1 加 UTF-8 BOM。
  - 生产库与检索库未动；语料原文样本外泄策略已拍板"脱敏后保留"并落地：
    answer_baseline_v1.jsonl 个人包名×3 中性化（docs/63 §11.5）。
  - 独立复审追补（R6-46/47，docs/63 §11.4b）：privacy_scan 暂存 blob 改按字节 +
    errors="replace" 解码，非法 UTF-8 不再炸穿 pre-commit；answer_backfill 在线端点
    价格缺失/为 0 拒跑（估不了费=封不了顶）。

## 2026-11-28

- **外部审计 run-1 第五轮加固（P1-C 评估口径 + P2 低成本项）**（`docs/63` §10、`待办清单` T44）：
  处置 18 条候选，新增 22 条回归用例；ruff 通过、全量 pytest 通过（1198 收集）、privacy_scan 0 命中。
  - 评估口径（5/6/17/18/19/20/21/69/72）：chunk_regress 拒不完整基线 + md_hash 内容绑定；
    eval_cluster 缺输入 exit 2、谓词对齐生产（dist 退役、F6 参与）、review_state 门禁；
    eval_retrieval nDCG 身份去重、grade 校验、矛盾标注拒绝、recall 只认正分级；
    qcheck carry/render 绑定 q_key/q_norm 稳定身份；审计簇内对数受 max_pairs 预算。
  - P2（4/8/9/10/11/12/24/33/45/46）：canonical 长题截断撞车守卫；normalize 单算子映射；
    cluster 去重占比/缓存内容哈希/见证 sha256 复验/短答案冲突闸；extract 字面 [] 标量；
    redact 正斜杠盘符；think 线性剥离；provider 响应 32MiB 上限。
  - 生产库与检索库未动；剩余 14 条（#25/#61/#64 主体需口径或句柄级原语，其余 P2）留待后续。

- **外部审计 run-1 第四轮加固（P1-D 资源预算 + P1-F 代码执行信任）**（`docs/63` §9、`待办清单` T44）：
  处置 13 条候选，新增 26 条回归用例；ruff 通过、全量 pytest 通过（1176 收集）、privacy_scan 0 命中。
  - 资源预算（16/37/40/43/63/65/77/82/83）：新增 `kb/pdfbudget` 共享预算
    （渲染像素/单图解码/图片累计/页数/TOC 基数，环境变量可覆盖）；OCR 渲染与 gate 像素指纹
    先按页盒几何核算再分配；convert_one 图片按 xref 尺寸解码前拒绝；chunker 空行 run 缓存、
    行内题号候选上限 64、编号剥离偏移推进；question_freq DOCX 去掉无限制外层 ZipFile；
    标注 XLSX 归档/展开/行列预算；失败 LLM 调用 token 计预算；TOC 页号语义校验。
  - 代码执行信任（13/66/79/84）：转换器 fallback 改精确文件路径加载（不再 sys.path 抢占）；
    backfill 仓内 vendored 优先；pilot 配置 python/repo_root 信任校验；
    样例脚本 import 根锚定本仓库；旧 DOC 读取子进程 + 120s 看门狗，
    convert_one CLI 拒绝 .doc，废弃 ps1 拒绝执行。
  - 生产库与检索库未动；剩余 25 条（P1-C 评估口径 9、P2 13、#25/#61/#64 主体）留待后续批次。

- **外部审计 run-1 第三轮加固（P1-B 身份与删除路径）**（`docs/63` §8、`待办清单` T44）：处置 10 条候选，
  新增 17 条回归用例；ruff 通过、全量 pytest 通过（1150 收集）、privacy_scan 0 命中。
  - 语料改写（31/32）：`lazy_images` 备份改 rel+内容双哈希键（平铺撞名不再丢备份）、
    备份逐字节校验通过才改写、`walk_files` 剪 junction/软链、原子替换代替原地写。
  - 试跑/删除（48/49 补强/52）：pilot `_safe_join` 委托 `paths.safe_join`（词法拒绝 `..`/盘符/ADS），
    复制改一次读入 + 读前后身份复核，目标软链拒写；purge 删前复验保留副本
    containment/非链接/非自身/完整 sha256，待删件 lstat 拒链接、解析须仍在 --roots 内。
  - 发布窗口（75/76）：`os.replace` 前按清单复核影子 sha256；`--swap-only` 实跑
    `run_gates`+`check_gates`，自洽伪造 PASS 清单不再被信任。
  - 身份归属（36/81/64 部分/78）：mdmap 同 stem 歧义按产物内容哈希归属、否则留孤儿
    （各源回退自己的文件）；extract/bookmarks 台账 src_path 开读前根/链接复验；
    脚本侧工作簿 md_rel containment、`_md_path` 返回已解析路径。
  - 生产库与检索库未动；#64 主体（句柄级 no-follow 收口）与其余 38 条留待后续批次。

## 2026-11-27

- **外部审计 run-1 第二轮加固（P1-A + P1-E）**（`docs/63` §7、`待办清单` T44）：处置 15 条候选，
  新增 22 条回归用例；ruff 通过、全量 pytest 通过（1133 收集）、privacy_scan 0 命中。
  - 只读语义（23/30/44/74）：`search._con` 与 `ingest_queue`/`dispatch`/`reconcile`/`report`/
    `eval_cluster`/`reconvert`/`build_db` 源库/`manifest --reconcile`、`--rollback` 预览/
    `taxonomy --list/--export`/`demo._counts` 全部 `mode=ro`；评测连接 `try/finally` 释放。
  - 门禁权威（26/27/28）：迁移 `020_gate_md_hash`，gate 结论绑定 md sha256；
    `extract --require-gate` 拒陈旧 pass（`stale_pass`）；registry hash 与台账源行对账
    （`identity_mismatch`）；真覆盖冲突 fail-closed 降 fail。
  - 报告新鲜度（54/56/57/58）：发布清单记 `gate_states` + `gate_inputs`（skip_log/retire_log/kb+WAL），
    `--swap-only` 复验；verify/status 库指纹绑非零 `-wal`；库在盘但打不开 → INVALID；
    SQL 聚合失败显式未知（`-`），不再伪装 0。
  - 金标治理（38/60）：G6b 只计 merge 合格样本（JOIN 当前 questions、排除 pending/disagree）；
    merge 孤儿清理前置并重判门禁；`golden_load` 绑定当前题目身份、重复 hash/坏形状整批拒绝。
  - 顺手项（59/22）：G1 自指/循环 `duplicate_of` 豁免拒绝；G9 `reviewed` 只认布尔 True。
  - 生产库与检索库未动；#25（遗漏撤销口径）与 #61（模型 artifact 身份）留待后续批次。

- **外部审计 run-1 首轮加固**（`docs/63`，提交 `8f5e8eb..271a325`）：审计报告 0 条 confirmed、
  84 条未验证候选；按"若成立后果最重 + 改法低风险"加固 19 条，其余 65 条分级进 `待办清单` T44。
  - 库身份/破坏性顺序：`db.ro_uri()` 统一 15 处只读 URI（文件名里的 `#/?` 不再改写目标库或绕开 `mode=ro`）；
    `manifests.prepare` 记 `db_identity`，跨库 `rollback --apply` 直接拒绝；回滚按当前归属重算
    canonical topic 与 witness；`seed_test_db --force` 改为"先校验源库、写临时库、原子替换"；
    `rehearse_migrate` 清理绑定预演专用目录并复核删除结果。
  - 路径边界：`kb/paths` 新增 junction/reparse 剪枝与 containment，`cluster`/`question_freq`/`doc_convert`/
    `purge_origin`/`gate`/`mdmap`/`pilot5000` 统一口径；`chunk_regress`/`chunk_diag` 的 `md_rel` 走 `safe_join`。
  - 导出与出口：新增 `kb/csvsafe` 作为唯一公式中和实现（四个 CSV sink）；`llm_client` 不再跟随 3xx
    （避免 POST 体与 Authorization 转发到重定向主机）；probe 输出整份抹 key；隐私门禁 `--staged`
    改读 index blob 并把跳过文件计入输出。
  - 标签治理：`review_resolve` 的 suggest 走 `labelspec.validate_label`，非法 qtype/difficulty 拒绝、
    词表外 topic 归一后留 pending，不再直接 COALESCE 进正式标签。
  - 门禁：ruff 通过；全量 pytest 通过（新增 27 条回归用例）；`privacy_scan` 0 命中。
  - 复核：另用一次性脚本在临时库/临时语料/回环 server 上重建对抗场景，47 项检查全 PASS，
    记录见 `docs/63` §6。

- **重抽状态分级与审计**（`docs/60` ISSUE-04、`docs/62 §3.5`）：
  - 真实补答溯源只由 `answer_source`/`answer_model` 证明；单独 `answered_at` 按可重算状态处理。
    `answer_state` 原本就未参与硬拦截，本次为两类软状态新增旧 qid/字段审计，并在 SAVEPOINT
    成功释放后才累计；`purge_orphans()` 增加可选审计参数，旧调用签名保持兼容。
  - 无法对齐的补答溯源、扩展治理标签或最后一份 `label_facts` 仍默认整篇/整批拒绝；
    未新增 schema、迁移或 CLI 参数，`--allow-state-loss` 及旧别名行为不变。
  - 生产只读备份 + 独立影子复跑确认 784 篇硬拦截没有减少；纠正“状态列是主因”的初稿判断，
    不宣称 T41 已可切换。扩展治理标签溯源与存量题量差异仍是后续前置，详见 `docs/62 §3.5`。
  - 只读溯源极端题量差异：9 篇文档贡献净增长 52.0%，输入指纹不变、旧题干 hash 零丢失；
    增长主要来自旧切题器超长块、46 条多题混杂隔离行及重复身份，精确预期仍须盲评，详见 `docs/62 §3.6`。

## 2026-11-26

- **切题精度闸**（`docs/61`，代码提交 `2166d6e`）：全量只读诊断后，对无提问语义的成题路径做降级。
  - 句中问号算显式问句（感叹式问号、目录点线行除外），问号后的“答案：/答：/解析：”尾巴摘到答案区；
    陈述句不当标题题；结构标签与代码形态标题不成题；框架语包裹的叙述句不是问句；
    无提问语义的编号陈述句留在父题答案（文档尚无题、试卷型文档、句中有问词/任务词的不拦）；
    标题行 + 短问句尾巴合并判定；题号带数量单位按题号识别，题干去全角页码。
  - 新增 `tests/test_chunker_precision_rules.py`（19 条）；`chunker.py` 模块 docstring 补“精度闸”与
    已知局限：陈述句标题、结构标签、框架问句降级后进 `leftovers(未识别正文)`，不再进入题块。
  - 行为取舍是精度上升、召回小幅下降；数字、归因与已否决方案见 `docs/61`。生产库未重切。
  - 门禁：ruff 通过；全量 pytest 通过；**`chunk_regress --check` FAIL**（仅空答案超出 ±2% 容差），
    回归基线未重建。处置与推荐方案见 `待办清单` T37–T42。
  - `docs/33` 同步；`docs/README` 索引新增 61。

- **切题精度闸第三轮**（`docs/61` §8，T38/T39/T40/T42）：
  - P6 增加文档级编程题判定 `_is_coding_doc()`（短标题 + 样例块 + 标题词，NFKC 归一，命中 48 篇），
    命中文档不启用“编号陈述句”闸；`chunk_v2` 出口统一去全角页码尾（去尾后长度 ≥6 才替换）。
    全量：题 +10、生产题 lost −8、弱题 5.42% → 5.45%。
  - 新增 `mianjing_kb/chunk_diag.py`（`python -m mianjing_kb.chunk_diag`）作为只读诊断 CLI：
    `diag / recall / regress-diff / ablate / self-check`，去掉会话目录硬编码路径，基线版本改用
    `--baseline-rev` / `--baseline-file`；`ablate` 增加“编程题模式”开关。
  - 指标口径：`q_tail_answer` 拆成 `q_tail_label`（尾巴带答案标记，真缺陷）与
    `q_tail_free`（多问句/示例）；归因见 `docs/61` §8.3。
  - 新增 `tests/test_chunk_diag.py`（4 条）。门禁仍为：ruff 通过、pytest 通过、
    `chunk_regress --check` FAIL（仅空答案超容差，基线未重建）。
- **回归基线与生产影子复核**（`docs/62`，T37/T41/T20）：
  - T37：`chunk_regress --make` 重建 `eval/chunk_regress/baseline.json`（9851 题 / 1555 空答案 / 465 弱题 / 28 探针），
    `--check` 转 PASS。
  - T41：生产备份 + 影子库 `--allow-empty-overwrite` 重抽 1430 篇（不带 `--allow-state-loss`）。
    题干 hash 只消失 0.4%、`label_facts` 孤儿 0.3%，但 784 篇被 `unmatched_governed_questions` 拦下；
    结论仍不切换，前置为分级状态损失策略 + 题量差异溯源 + 盲评。
  - T20：`batch_label` 新增 `--golden-export N` / `--golden-out`（从 `questions` 按 topic×qtype 分层扩金标，
    staging 已清空时可用），产出 500 条待填清单；`tests/test_golden_export.py` 2 条。
  - `docs/33`、`docs/README`（新增 62）、`docs/61` §5/§8 同步。

## 2026-11-25

- **外部 review ISSUE-01～07 复核与定点修复**（`docs/60`）：外部补丁基线 `05fa028` 与当前
  `7bbab58` 冲突，未直接应用；逐项移植有效修复，并拒绝其自定义库 `online` 锁、预览迁移等回归设计。
  - **ISSUE-04 `extract` 重抽状态保护**：`store()` 同 `q_norm_hash` 继承答案、`answer_state`、补答溯源和
    治理字段；新源答案非空时以源文为准。无法对齐的模型溯源、人工治理字段或最后一份 `label_facts`
    默认回滚当前文档/整批 purge，输出 `state_loss` 清单并非零退出；`--allow-state-loss` 显式放行，
    兼容旧 `--allow-answer-loss`。普通源答案和可重算状态不阻止正常内容变更。
  - **ISSUE-03/05 `answer_backfill`**：`--apply` 在目标库父目录的 `kb.lock` 内覆盖选题、模型调用和写回；
    UPDATE 校验 qid、原题干、空答案和来源，陈旧目标计 `guard_skipped` + `error`，不虚报成功。
    预览/stats 只读且不拿锁；负数 limit 在 CLI 和函数入口都拒绝。
  - **ISSUE-07 `answer_state`**：预览继续只读、不迁移；`--apply` 在统一写锁内完成迁移、分类和回填，
    自定义库不再误抢生产锁，保留 `--only-missing`。
  - **ISSUE-01/02 `batch_label`**：逐 hash 重置事实同步标志，修复跨 hash 污染；merge 在 UPDATE 前按实际
    写入表达式统计 `merged_changed` / `merged_kept_existing`，覆盖七个字段的 NULL/空值矩阵。
  - **ISSUE-06 `status`**：`attention` 纳入 `INVALID` 门禁。
  - 新增状态继承、fail-closed、purge 保护、锁边界、陈旧目标和统计矩阵等回归测试；`docs/33`、`docs/49` 同步。
    未改 schema migration、依赖或生产库。当时剩余的 14 条 P2 已在同日后续批次收口，见下条。
  - 门禁：五个定向测试文件 **163 passed**；ruff 0 告警；compileall / pip wheel 通过；
    全量 pytest **919 passed / 5 skipped / 6 xfailed**（930 collected）；privacy_scan 307 文件 0 命中。
- **真实样本抽查后的编号题边界完善**：Kafka / 网易 / 阿里三篇临时语料回放显示后续编号题被粘进
  上一题答案；`chunker` 补齐纯题号、Markdown 编号标题、行内普通题号、任务句/填空题语义与列表状态边界，
  并修正 R8 超长续块的 `a_segs` 精确偏移，新增 11 组回归。raw 题数分别从 17 / 8 / 10 提升到
  26 / 11 / 21；extract 为 26 / 8 / 21，空题干均为 0。网易四个同题干“检查程序”仍按既有 `q_key`
  去重，阿里 21 题含 OCR 重复候选，两者保留人工复核项，不改稳定身份或 schema；生产库与语料未动。
  - 门禁：全量 pytest **931 passed / 5 skipped / 6 xfailed**（942 collected，75.49 s）；ruff 0 告警；
    compileall / pip wheel 通过；privacy_scan 307 文件 0 命中；`chunk_regress --check` PASS。
- **`docs/60` 剩余 14 项 P2 收口**：统一负数 limit 与入口 UTF-8；修正 `--doc-list` 退出码/逐篇诊断、
  `answer_state --only-missing` 子集与全库口径；题池预览/执行产物隔离并保留完整回滚文本；预览统一只读，
  apply 使用目标库父目录锁，配置的 `面经库.db` 使用 `online`，其余目标使用 `kb`；staging、retire、clean_qtext
  补齐热备份/单事务。qsalvage 拆分同步候选键，retire/qsalvage 只清理本次受影响且无 dependents/variants/candidates
  的 canonical，保留无关簇并重算幸存 witness。LLM 修正 Ollama `/no_think` 判定与微信号变体脱敏；schema 自检补
  答案治理列；OCR 文档统一 v2.1.5 / `KB_OCR_ENGINE_DIR`；Ruff CI 覆盖 scripts。
  - 独立复审补充：空 doc-list 在拿锁/建库前退出；retire/clean_qtext apply 输出热备份路径；候选簇参与 canonical
    空簇判定；默认 20 篇切题回归的两条过宽问句规则定点收紧，未重建基线。
  - 门禁：全量 pytest **987 passed / 5 skipped / 6 xfailed**（998 collected，93.34 s）；Ruff、compileall、wheel 通过；
    privacy_scan 307 文件 0 命中；默认 `chunk_regress --check` PASS（9898 题、空答案 1548、弱题 467、缺 0 篇）。
    未执行生产重抽；该批次随后提交为 `4e042b8`，未推送；生产仍按 A 档增量，B 档单独评审，C 档暂不重切。
- **独立复审补充修复**：普通 Ollama `chat()` 在服务端 JSON 配置开启时仍发送 `/no_think`，只有本次 JSON
  调用可省略；`--doc-list` 兼容 UTF-8 BOM 空清单并在写操作前退出；旧 schema 的
  `answer_state --only-missing` 预览不再查询缺失状态列。`chunker` 仅补无逗号数量问句和
  “在……当……时，……”独立场景问句边界，继续排除说明句；两条真实样本恢复成题，默认 20 篇指标保持
  9898 题 / 1548 空答案 / 467 弱题 / 缺 0 篇，未重建基线。
  - 门禁：全量 pytest **993 passed / 5 skipped / 6 xfailed**（1004 collected，84.05 s）；Ruff、compileall、
    wheel 通过；privacy_scan 307 文件 0 命中；`doc_audit` 64 份文档 0 问题。未执行生产重抽或生产写入，未推送。
- **文档状态头门禁收尾**：补齐 docs/52、57、58、59 缺失的状态头；`doc_audit` 64 份文档 0 问题。
- **canonical 自动链式误合治理**（`docs/60` §4）：`question_freq.cluster()` 从 DSU 传递闭包改为
  代表题星形挂靠，成员必须直接与中心达到 Jaccard 阈值；剩余成员重新选中心。`report` 暴露代表题，
  canonical 标题/ID 粘性/topic/witness 与增量吸附口径对齐；审计改判星形不变量，高相似跨簇不再单独
  判 FAIL。无 schema 或 CLI 变更，生产派生表未重建。同步修正 G9 已实现、A/B 档已上线、C 档未执行，
  以及 canonical 稳定键与 refresh rollback 快照保留 3 份等过期口径。
  - 门禁：canonical/共用聚类/审计定向 **44 passed**；全量 pytest **1000 passed / 5 skipped / 6 xfailed**
    （1011 collected，86.28 s）；Ruff、compileall、wheel、privacy_scan、`doc_audit`、`chunk_regress --check`
    均通过。未执行生产重抽、生产 canonical 重建或推送。
- **LLM URL fragment 脱敏**：`_sanitize_url()` 将敏感参数清洗扩展到 fragment，覆盖
  `#access_token=...` 与 `#/callback?signature=...`；普通 fragment 保持原样。聚焦复审后补齐
  大写 scheme、非法 URL、OAuth 键、相邻 URL、合法逗号路径、`;`/`&amp;` 与 fragment `?` 前缀等边界。
  LLM 客户端 **92 passed**，全量 pytest **1013 passed / 5 skipped / 6 xfailed**（1024 collected，89.79 s）；
  Ruff、compileall、wheel、privacy_scan、`doc_audit`、`chunk_regress --check` 均通过。
- **`batch_label` 剩余 CR-06/08/09/10/11 收口**：新增 opt-in `--strict-quality`，默认 merge 口径不变；
  候选用 `fetchmany` 流式扫描并在无过滤时保留 SQL `LIMIT`，启用过滤时维持完整 skip 统计；跳过清单改
  append 且带 `run_id/hold_reason`；prompt 增加有界来源与相邻题上下文，各字段先完整脱敏再截断；
  失败/trace 日志按首次写入懒打开并复用句柄、逐条 flush，trace raw 写盘前脱敏。无 schema 或数据迁移，
  CR-07 语义评测仍待金标/人工抽样。独立复审后聚焦回归 **102 passed**，相关回归 **213 passed**，
  全量 pytest **1031 passed / 5 skipped / 6 xfailed**；Ruff、compileall、wheel、privacy_scan、`doc_audit`、
  `chunk_regress --check` 均通过。未执行生产写入、真实模型批次或全库重抽。

## 2026-11-24

- **外部 review（mianjing-kb-main(3).zip）ISSUE-01/02/05/06/07 落地**：
  - `chunker`：章节标题只加 `汇总` 一个词（覆盖"面试题汇总"），并抽出 `_is_section_title()`
    加三道闸（长度 ≤24、无 `？`、无提问词）后统一四个调用点、统一 NFKC。补丁原提议的
    `基础/进阶/提高/篇/经验/编程/框架/技术栈/知识体系` 实测会让 20 篇回归语料弱题 477→490，
    且生产库会误杀"为什么要使用 Executor 线程池框架"等真题，故不采用（`docs/52` §3）。
    新增 `tests/test_chunker_title_regression.py`（4 个已覆盖标题 + 6 个 xfail 已知缺口 +
    10 真题正例 + 4 条生产反例）；`python -m mianjing_kb.chunk_regress --check` PASS。
  - `status`：`verdict` 只认明确 `PASS/FAIL`；`STALE` 一律 `INVALID`，`ABORT/ROLLED_BACK/
    ROLLBACK_FAILED/UNKNOWN/缺失` 也映射 `INVALID`（旧实现"不是 FAIL 即 PASS"）。
  - `llm_client.redact`：新增本机绝对路径遮罩（Windows 盘符、UNC、`/home`、`/Users`、
    `/mnt/<drive>/Users`，带空格路径走引号分支），并保证技术 URL 的 path 不被误遮。
  - `taxonomy.prompt_lines`：超预算不再静默——`prompt_stats()` 给出省略的分组/标签数，
    `prompt_lines` 同时向 stderr 打警告。
  - `extract --limit`：负数在解析后立刻 `ap.error`（Python 切片会把 `-1` 解释成"除最后一件外全做"）；
    `0` 仍表示不限制。
- **口径文档修正**：`docs/29` 标为 2026-11-19 历史快照（原先自称"唯一现行基线"），`docs/32` 标注
  §4 为中间快照、当前数量以 `docs/51 §8` 为准，`docs/README` 规则 3 同步；`docs/32` 补
  "只有 PASS/FAIL 才是结论"。
- **review 报告中的数据类结论已过期**：报告称"标签覆盖 0.18%（36 条）、金标 0、空答案 26.46%"，
  那是 `docs/47` 时点。当前（`docs/51 §8`）：有标签 17,090、金标 60（G6b PASS）、
  待打标 49、空答案 1,035；补答与打标均已落库，不需要按报告的"冻结标签体系"建议回退。
- **新 chunker 生产重抽：影子验证完成，生产未切换**（`docs/53`）：在线备份 131 MB →
  影子库全量重抽 1,430 篇（68.5 s，0 报错）→ 对比。结果 19,913 → 49,416 题、去重题干
  11,848 → 21,687、生产独有题干消失 3,629（30.6%）、`label_facts` 孤儿 3,005（29.5%）、
  补答 4,233+947 因 `store()` 只重挂标签而被抹平。回滚演练（副本）换库/还原各 0.06 s、
  `integrity_check=ok`、逻辑指纹复原一致，生产指纹 `prod_untouched=true`。
  另记录一个操作陷阱：`verify_ledger` 会写生产 `build/verify_report.json`，影子库不能直接跑门禁，
  需先 `refresh` 出影子检索库。
- **`extract --doc-list` 定向补切**（`docs/54`）：新增最小开关，只重切清单内 doc_hash，
  未知 hash 计数不报错，并强制跳过孤儿清理（`purge_skipped="doc-list"`），避免误删未处理文档的题；
  测试 `test_doc_list_processes_only_listed_docs`。
  影子验证：A（生产 0 题）+B（无标签无补答）共 92 篇、1,789 题、2.5 s，
  `label_facts` 零损失、补答 4,233/947 不变、去重题干 +917、旧题干仅消失 11 个。
  C 档（有标签/补答的 683 篇、41,983 题）不动；落生产需连带 answer_state/打标/补答/`refresh --reembed`。
- **A 档已落生产 + 补答 + 检索库重建**（`docs/55`）：先双库 backup API 快照，再
  `extract --doc-list` 50 篇 312 题（0.7 s）、新题判边界（ok 148 / no_answer 154 / boundary 10）、
  `answer_backfill` 补答 43 条 / 拒 20 条（34.7 s，qwen3-4b）、`refresh --reembed` 20,225 题 + 20,225 向量
  （442.6 s，G1–G5+G8 PASS，旧库留 `rollback/面经库-20261124-210551.db`）、`verify_ledger` 全 PASS。
- **`answer_state --only-missing`**：发现全库重算式 `--apply` 会改写约 5 千行历史治理状态
  （ok 14,645→19,026 等），故只允许补空值；新增开关与哨兵测试
  `test_only_missing_keeps_historical_states`，生产已有状态一行不动。
- **B 档已落生产**（`docs/56`）：42 篇 1,477 题（2.0 s）、新题判边界 +1,352 ok、补答 16 条、
  `refresh --reembed` 21,643 题 / 21,643 向量（375.5 s，G1–G5+G8 PASS）、`verify_ledger` 全 PASS。
  A+B 合计：19,913 → 21,643 题、去重题干 12,765、`label_facts` 仍 10,194/孤儿 0；
  落库结果与 `docs/54` 影子逐项一致。当前待打标 1,546 条（B 1,365 + A 181）。
- **新题打标落库 + 83 条终审处置**（`docs/57`）：1,490 条打标入 staging（1,910.8 s，failed 3、
  `skipped_code` 53），复核 agree 29 / disagree 41；首次 merge 被质量门禁拦下
  （`pending_review=42`）。83 条按"能落词表则 `suggest`、否则 `drop`"处置：24 条采纳建议、
  59 条丢弃（42 pending 含 15 碎片 + 27 词表外 topic，17 disagree 建议 topic 不在词表）。
  `--review-resolve` 后 `merge` PASS：merged 1,431、`n_review_hold 0`，顺带 `hash_consistency`
  补齐 topic 33 / tags 31；`refresh --reembed` 357.9 s（G1–G5+G8 PASS，快照
  `rollback/面经库-20261124-225456.db`），`verify_ledger` 全 PASS。
  标签覆盖 17,424→18,793 行、tags 空 4,310→2,850、`label_facts` 10,194→11,075、
  其他主题占比 4.18%、staging 清零。剩余未标：新题区间 106 行（碎片/drop/失败），老题存量 2,744 行。
- **词表对齐 + 存量打标收尾**（`docs/58`）：`meta/topic_rules.yaml` 的 `label_topics` 补
  `HTTP/Shell/Go/网络安全/安全性`（词表 48→53），`topic_aliases` 补 20 条近义归一
  （网络→计算机网络、数据结构→算法、awk→Linux、AOP→Spring 等），坚持"能归则不扩词"。
  被 drop 的 56 条重打 → 33 条落库；新题残余 72 条 → 17 条落库、45 条碎片跳过、8 条「其他」留白。
  历史存量 2,744 条实测 39.7 s 结束：2,656 条被质量规则判为 OCR 碎片，仅 31 条可标且「其他」占比
  51.6% 触发门禁，已全部 drop——结论是存量问题属数据质量，不是打标遗漏，应走碎片清洗/回源重抽。
  最终有标签 18,844 行、tags 空 2,799、`label_facts` 11,111、其他主题 4.24%；
  `refresh --reembed` 329.4 s（快照 `rollback/面经库-20261124-232653.db`），`verify_ledger` 全 PASS。
- **历史碎片隔离（`docs/59`）**：用与 `batch_label` 相同的谓词从现库重算（2,656 条，与上轮
  `skipped_code=2656` 一致），主因是「多题混杂」2,493 条。新建 `question_noise`（questions 同构 +
  `reason/quarantined_at`）与 `label_facts_noise`，单事务复制后从 `questions`/`label_facts` 移除：
  moved 2,656、moved_facts 34、`integrity_check=ok`。首次 `refresh` 被 `md_zero_questions` 拦下
  （27 篇文档全部题目都是碎片），改为把"整篇 0 题"的 28 行退回 `questions`，隔离净 2,628 条。
  最终题数 19,015、tags 空 171、`label_facts` 11,092（孤儿 0）、其他主题 4.82%；
  `refresh --reembed` 299.3 s（快照 `rollback/面经库-20261124-234957.db`），`verify_ledger` 全 PASS。

## 2026-11-23

- **首批打标 500 条 + 词表对齐（`docs/50`）**：`meta/topic_rules.yaml` 新增 `label_topics`
  （数据库 / 缓存与中间件 / AI与大模型 / 项目与行为 / 工程与质量，词表 40→45）与
  `topic_aliases`（组名→主题归一，如 `算法与数据结构→算法`）；`labelspec.validate_label`
  支持别名归一，不再把组名整批改写成“其他”。新增不变式测试锁住“每个一级组必须可落合法主题”。
  首批 500 条：`other_topic_rate` 19.2%→6.6%，pending 54→0，merge 落库 495 条；
  `refresh --reembed` 后 G1-G5+G8 PASS（topic 改动会让向量元数据过期，必须重嵌）。
  第二批 200 条：`other_topic_rate` 11.5%，落库 195 条；两批合计 690 条，
  有标签 36→726，待打标 239→159。
- **标签维度 P0（`docs/50` §8）**：`kb.vocab.tag_stopwords()`（topic/组名/qtype/岗位）
  从 tags 剔除，`tags.max_items` 8→4，prompt 明示不重复其它字段。实测：平均标签 7.44→3.77、
  维度重复率 37.8%→0%，吞吐反升到 20–22 条/分钟。存量行用 `scripts/clean_staging_tags.py`
  在 merge 前统一清洗（dry-run 4,500 行：剔维度词 7,147、截断 10,072）。
- **词表 P1 扩充（`docs/50` §9）**：二级标签 100→131（31 个来自 ≥5 次的高频自由标签）、
  别名 44→83、合法 topic 45→48（PHP / Android / 正则表达式）；`prompt_lines` 预算 110→170，
  防新词表被截断。运行时事实源 `label_taxonomy` 已同步补齐（added 31、别名更新 20 行）。
- **pending 留因（`labelspec` + `write_staging`）**：词表外主题写成
  `topic_out_of_vocab:<模型原话>`，`labels_staging.review_note` 落盘；此前 pending 行
  只留一个"其他"，人工终审无从判断该归哪个桶。补 `test_staging_keeps_review_note_for_pending`。
- **迁移 019 `answer_source` + 空答案批量补答（`docs/49`）**：`questions` 加 `answer_source`/`answer_model`/
  `answered_at`，本地 qwen3-8b 逐题补答空答案（排除 `toc_noise`、题干 <6 字），`llm_refused`/`llm_error`
  只留痕不写正文；每 50 条提交、可断点续跑。`kb status` 增加「补答 llm / 拒答」行；回滚一条 SQL。
- **打标 60 条探针（`docs/48` §7）**：新词表 + 新 prompt 下随机 60 条待打标题，`other_topic_rate` 16.7%
  （10/60，`docs/45` 同口径为 34.55%）；卡合并的只剩 `pending_review=8`，全部是越界上位词，成为 P1-3 的样本。
- **补答 pilot（`docs/48` §6）**：30 `boundary_gap` + 20 `no_answer_source`，qwen3-8b，50 题 37.5 s、
  拒答 12、答案中位 53 字；题干残缺居多，结论"不做全量补答"，先修切块。脚本 `scripts/pilot_answer_backfill.py`。
- **复盘处置（`docs/48`）**：`kb status` 对过期门禁报告改输出 `verdict=INVALID（报告 PASS 已过期）`（原样打印
  PASS 会误导）；`docs/32` 门禁表加"实际强制"列并换新基线（19,913 / canonical 11,002 / 标签 36）；
  新增 `mianjing_kb.chunk_regress`（20 篇固定 `doc_hash`，题数/空答案/弱题/probe 四项 + 容差判定，
  基线 9,858 题），改切题器前后可比；补 `test_seed_persists_without_caller_commit`（写库后关连接重读，
  防 `--seed` 回滚复发）；删 0 引用模块 `baseline_stats` / `label_samples`，`docs/33` 收录 12 个
  `python -m` 入口；8 篇文档补状态头并进索引，`doc_audit` 恢复 `[ok]`。
- **项目复盘（`docs/47`）**：只出结论不改代码。判定三处过度设计（G6b 金标空转、99 区/`pilot5000` 线、
  文档与词表治理超前于数据）、一处真实跑偏（36/19,913 标签覆盖 vs 60 篇文档 10 个门禁）、
  错漏按 P0/P1/P2 分级（P0：26.4% 空答案 + 切块标题题 + 门禁 `STALE` 仍显示 `PASS` 且 G6/G6b 不在
  `REQUIRED_GATES`）。给出两周收敛路线，并明确"标签到 1,000 条前治理层只修 bug 不加功能"。

- **迁移 018 `answer_state`（答案来源标记）**：`questions` 新增 `answer_state`，由
  `python -m mianjing_kb.answer_state --apply` 按结构回填——`ok`（有答案）/`no_answer_source`
  （该文档过半题无答案，来源只列问题）/`boundary_gap`（同文档多题有答案、此题空，疑似切块错位）/
  `toc_noise`（连续 ≥8 块空答案且标题式）。当前 14,645 / 2,654 / 2,526 / 88。`status` 增加
  「答案来源」行，老库无该列时自动省略。抽检不再把"素材缺答案"算成切块缺陷。
- **新增 `mianjing_kb.qcheck`（固定抽样校验集）**：`make`（按 answer_state 分层 + `--carry` 继承
  旧判定）/`render`（导出可通读 md）/`stats`（三档 + 严格/可用率 + "有答案口径"）。首版样本
  `eval/qcheck/set-20261123.json`：253 题（200 新 + 53 沿用），已有 53 条标签给出全样本 26.4%/45.3%，
  有答案口径 35.9%/61.5%。
- **标签管线跑通并首次落库**：本地 qwen3-8b 打标 60 题（55 产出、5 条代码碎片跳过，296 s），
  G6 门禁第一次因 `pending_review=6` + `other_topic_rate=34.55%>25%` 拦下；19 条 `其他` 全为产品/运营/
  HR 场景题，词表（10 一级 / 83 二级，纯技术向）覆盖不到。按人工终审 `drop` 出 staging 后
  `--merge` 成功 36 条、gate PASS，`status` 变为「有标签 36 / 有难度 36」。词表补「产品与运营」为下一步。
- **G4 门禁的一次真实拦截**：标签 merge 后直接 `refresh` 被 G4 判 `vec_metadata_mismatch 36 rows`
  并阻止切换（线上库未动），`--reembed` 后恢复 PASS——向量 metadata 里带 topic/position/tags 快照，
  改标签必须重嵌入。
- **词表补全（`docs/46`）**：`meta/tag_vocab.yaml` 新增一级组「产品与运营」（9 项）「求职与行为」（8 项），
  生产 `label_taxonomy` 由 83 行 / 10 组 → 100 行 / 12 组；`meta/topic_rules.yaml` 的 `title_only_rules`
  在 `非技术` 兜底前插「产品运营」「HR与求职」两条，topic 枚举 38 → 40。同时修三个"改了也不生效"的坑：
  `taxonomy.prompt_lines()` 默认预算 `10 组 / 60 标签` 早已截断（改 14/110 + 新增不截断测试）；
  `kb.taxonomy.seed()` 缺 `commit` 导致 `--seed` 打印 `seeded` 却回滚（补提交）；prompt 的"拿不准选其他"
  改为按领域就近映射、`其他` 只作兜底。19 条被 G6 打回的 `其他` 题重打验证：`其他` 率 73.7% → 47.4%，
  新主题归入 HR 2 条 + 产品运营 1 条。

## 2026-11-23（更早）

- **新增 `mianjing_kb.qsalvage`（空答案确定性回收）**：把 `…？答：…` 挤在同一行的题答拆回
  `q_text` / `a_text`（54 条候选、已拆 52 条，2 条同文档已有同题跳过），按 `extract` 同口径重算
  `q_norm/q_norm_hash/simhash/q_key` 并同步 `canonical_dependents`/`question_variants`；同时把
  `a_text='\n\n'` 这类纯空白归一到 `''`（SQLite `trim()` 不去换行，两个统计口径此前差 20 条）。
  纯函数 + dry-run 默认，产物 `split.csv`/`retire.csv`/`answer_missing.jsonl`/`runs_review.json`。
  生产效果：空答案 5,320 → 5,268（26.46%），canonical 11,046 → 11,002，variant 仍 19,913；
  `refresh --reembed`（410 s）与随后的 copy-vec refresh（80 s）均 PASS。记录见 `docs/44`。
- **补答可行性 pilot（不入库）**：本地 qwen3-8b 对 24 条空答案题生成答案，均值 7.4 s/题、p95 10.7 s，
  4 条正确拒答（含 2 条噪声行），2 条事实错误（8:1:1 归因、HashMap 初始容量），约 58% 可直接背。
  全量 5,216 条单并发约 10.7 h；是否入库仍待决策。
- **反例记录**：用当前 `chunk_v2` 对 659 个含空答案文档重切，得到 36,515 题 / 6,750 空，比生产更差
  （章节标题被切成题）——重跑 `extract` 前必须先修 chunker 的"标题题"，否则是负优化。

## 2026-11-22

- **生产题目质量随机抽检（55 题）**：固定种子分层抽 40 普通 + 15 迁移改写题通读判定，严格准确率
  **25.5%**（95% CI 约 14–37%）、可用率 **43.6%**；31 条不可用里 19 条是答案为空、8 条答案错位、
  7 条多题粘连。全库对照：空答案 5,300 题（26.6%）、题干 >200 字 201 条、目录点线 121 条。迁移前后
  空答案数与逐题型比率完全一致，说明本次迁移未引入质量问题，也未解决既有问题。记录见
  `docs/43-生产题目质量抽检-2026-11-22.md`（明细含原文，只留本机）。

- **归一器 v2 生产迁移（T35 落地）**：`preflight` 确认生产 schema 已到 017、无待应用迁移，遗留的只有题目侧
  归一版本。dry-run 显示 19,916 题中 403 题 `q_norm/q_key/simhash` 变化（行首序号被剥）、3 题因同文档
  同新 hash 碰撞删除；先按 SQLite Backup API 备份 kb 与线上库（125.0 MB / 405.3 MB，quick_check ok），
  再 `--apply` 单事务写 19,913 题，随后 canonical 全量重建（11,046 簇 / 19,913 variant / 悬空 0），
  `refresh` 首次因 403 行向量对不上而 ABORT（线上库未动），`--reembed` 重嵌入后 G1–G5/G8 全 PASS、
  原子切换、`status` PASS（19,913 题 / 19,913 向量）。金标 50 条 hybrid recall@5 0.7386、MRR@10 0.6616
  与迁移前逐条一致；golden 中 2 个期望 `q_key` 按新归一重算。过程与回滚见
  `docs/42-归一器v2生产迁移-2026-11-22.md`。

- **外部审查修复（P1 外发授权 + P2 短查询排序 + P3 迁移文档）**：P1——外发边界原先按 `LLM_PROVIDER`
  判定，`LLM_PROVIDER=local` + 远程 `LLM_BASE` 可绕过 `LLM_ALLOW_CONTENT_UPLOAD` 与脱敏；
  改为按实际 endpoint 判定（`is_local_endpoint()`：localhost/127.0.0.0/8/::1 之外一律视为外发），
  `resolve_config` 增加 `local_endpoint`，`chat()` 与网络层 `_post()` 双重拒绝 + 非本地一律脱敏，
  `LLM_BASE` 校验 http/https、禁 userinfo/空白。P2——短查询走 LIKE 兜底时原按 `qid` 截断，
  改为“题干完全相等 > 题干包含 > 仅答案包含，题干出现次数多者/更短者优先，最后 qid 稳定平局”。
  P3——`docs/22` 补 001–017 迁移清单（载体：独立 SQL 仅 001/003/004/005/007/008，其余代码内），
  并注明“代码存在 ≠ 生产已应用”，生产状态以 `preflight` 实测为准。隐私规则同步收窄到通用盘符
  （任意 `盘符 + 根`，不再依赖目录白名单），顺带清掉 `docs/04`、`docs/archive/01`、待办清单里 3 处
  `pwsh.exe` 全路径。四类新增回归用例（local+远程未授权/已授权脱敏/_post 兜底/回环免授权、短查询排序、
  单级盘符路径）。

- **公开仓库禁写本机绝对路径：规则加宽 + 推送前门禁**：`privacy_scan` 的 `abs_path` 原来只认
  `Users/dev/utools/my-resource/Project/Infra` 这几个白名单前缀，盘符后接别的目录（如 `TMP` 下两级）
  这类同样暴露本机布局的路径直接漏检；改成“盘符 + 至少一级目录”后全仓复扫，捞出 19 处历史遗留：`docs/35` 与
  `docs/CHANGELOG` 里的试跑目录（盘符 + `pilot` 两级）统一改成 `<PILOT_ROOT>` 占位符，`tests/test_highrisk_tools.py`
  的两处合成测试路径按行标注 `privacy-scan: allow`。新增 `scripts/hooks/pre-push`（POSIX sh）+
  `scripts/hooks/install.ps1`（UTF-8 BOM、兼容 5.1/7）：推送前自动跑 `python -m mianjing_kb.privacy_scan`，
  命中即 `exit 1` 阻断；解释器优先读 `.git/hooks/pre-push-python`（安装时探测写入，避免仓库出现本机绝对路径），
  再回落 `KB_PYTHON` → `python`/`python3`/`py` → `.venv`，全不可用只告警不拦。探针实测：
  `docs/_tmp_privacy_probe.md` 写入一条盘符 + 两级目录的假路径并暂存后，钩子报 `[scan] 271 个文件，命中 1 处`、`exit 1`；
  清理后全仓 270 文件 0 命中。配套 `tests/test_privacy_scan.py` 补“任意盘符路径都命中、占位符不误伤”用例。

- **原始 PDF/DOCX 全链路小规模测试 + 检索层 F1 修复**：11 件原始文件（8 pdf + 3 docx，55 页）在独立测试库
  （`build/test-run-2026-11-22/`）从头跑 intake→classify→convert→gate→extract→canonical→build_db→embed→verify→refresh：
  11/11 转换、219 题零空答案、G1–G5/G8 全 PASS，生产库指纹前后一致。报告 `docs/41-原始PDF-DOCX全链路小规模测试-2026-11-22.md`
  记录 5 项发现；其中 F1（`bge-small-zh` 把 ThreadLocal/Kafka/JVM/Redis 全映射成 `[UNK]`，余弦 1.0，
  叠加整句短语匹配失效导致 `X 是什么` 首位错）当日修复：`search.py` 新增 `latin_terms` / `entity_route_terms`
  （仅单实体且中文 ≤6 字的短问）、`keyword_search(allow_entity_route=)` 词项回退、单实体短问的向量候选聚焦、
  `_row_has_term` 去空白归一、并列破除 `entity_tiebreak`。50 条金标 recall@5 0.6932→0.7159、MRR 0.6508→0.6521；
  期间否决了两版会回退的方案（+0.0041 加权 ≈15 个 rank 槽、无闸门词项 OR 灌噪声）。新增 6 条用例，全量 pytest 740 collected 全绿。
  未修（本轮）：F2（`source_path` 恒空）、F3（`refresh` 不落 `verify_report` → `status` 恒 STALE）、F4/F5（题干 Markdown 残留、md 命名两套并存）——F2/F3 见下一条同日修复。

- **F2/F3 修复（同一轮测试的后两项发现）**：F2——`search.py` 的 `source_path` 原先只按
  `doc_contents.mirror_hash=q.doc_hash` 连接，正常文档 0/219 命中，恒空；改成 `doc_hash` 优先、
  `mirror_hash` 兜底（孤儿 md 题）的标量子查询，并用“题库/ 优先 + 最短”只挑一条 md，
  避免生产 48 组“同一 doc_hash 多份 md”把结果行放大。新增 2 条用例。F3——`refresh.py` 切换成功且
  `_mark_indexed` 回写之后，新增 `_stamp_verify_report()` 对线上库重跑 G1–G5/G8 并落
  `verify_report.json/.md` + `backfill_plan.csv`（报告必须晚于 `indexed_at`，否则又盖旧指纹；写失败只告警不回滚）。
  测试环境实测 `status` 由 `STALE` 转 `PASS verdict=PASS`；新增 1 条用例。详见 docs/41 §10–§11。

- **canonical 正向合并审计（补“该合的能合”这一半）**：新增只读审计 `python -m mianjing_kb.canonical_audit`
  （`mianjing_kb/canonical_audit.py`），按 canonical 的 Jaccard 契约精确枚举题对，量化四件事：契约召回
  （≥0.7 是否同簇）、链式传递（同簇但 <0.7 的对）、改写证据（同簇且 q_norm 不同）、候选带 [0.65,0.7) 计数。
  生产 20010 题实测：20496/20496 契约对同簇、跨簇 0 → PASS；同簇 20879 对里 4412 对文本不同（真改写合并）、
  383 对低于阈值（链式）、候选带 871 对只拆不合。同时新增 `tests/test_canonical.py` 两条正向/边界用例
  （0.812 改写跨文档合簇、0.692 语序调换按契约拆开）与 `tests/test_canonical_audit.py` 3 条。
  测试库注入改写副本探针：219→224 题、220 簇，3/3 改写合到原簇，0.692 对照未合；但暴露反向风险
  （`什么是springmvc` 并入 `什么是spring?`，0.727）→ 记为 F6（短题 Jaccard 过合），修复方案见 docs/41 §12.7，未实施。

- **F4/F5 修复**：F4——新增 `mianjing_kb/kb/qtext.py::clean_question_text`，在 `extract` 落库前解 `**…**`、
  剥行首题号（`**1** 、`/`10.`/`第5题：`/`（3）`）、收空格；题干含围栏/反引号/换行/花括号/分号或
  `int**` 指针写法时整段不动，`a_text` 一字不改；`q_norm`/`q_key` 仍按原串，身份不漂移。
  测试库重抽后 `q_text` 含 `**` 50→0、`a_text` 44 不变、题数 219 不变，`refresh --reembed` 全链 PASS。
  F5——`gate.py` 新增 `_is_hash_variant_of`，同目录同 stem 且 hash8 对得上 `doc_hash` 的
  `__/_<hash8>` 产物不再记 drift；本轮测试环境 `gate --audit` 的 drift 11→0，真正指向别的目录仍报 drift。
  新增 5 条 qtext 用例 + 2 条 gate 用例；存量 md 命名统一（997/28/409 三套）未迁移，单列。详见 docs/41 §13。

- **F4/F5 生产落地（线上生效）**：全量 `extract` 被实测否决——生产 25 篇抽样重切后 16 篇题集不同（合计 227→835 题），
  等于全库重切 + 重建标签/canonical/向量。改为新增 `mianjing_kb/clean_qtext.py`：只对存量 `questions.q_text`
  过 `clean_question_text`，`q_norm`/`q_norm_hash`/`q_key`/`a_text` 一律不动（默认 dry-run，`--apply` 才写，走 kb 写锁），
  并加 3 条用例。清洗规则同步收窄：空格整理只在真的解掉 `**`/剥掉题号时做，生产 dry-run 由 1552 条降到 760 条
  （排除 TOC 点线与乱码行的顺带改写）。生产执行：`kb.sqlite` 与 `面经库.db` 先备份到
  `build\backup-2026-11-22-f4\`；`clean_qtext --apply` 改 760 条后按 qid 定点同步线上库的 `questions.q_text`
  + 该行 `questions_fts`。结果：题 20010 / 向量 20010 不变、`q_text` 含 `**` 434→28（残留均为单边 `**`，
  属成对才解的预期保护）、FTS 20010 行且 `MATCH 'redis'` 正常。`refresh` 无法用于生产重建：`build_db` 的排除表
  会把 38 篇退役源对应的 94 条历史题挡在发布池外，导致向量对齐 ABORT，故本轮不重建、只定点洗显示。
  F5 生产 `gate --audit` drift **0**（collisions 14、missing 24 为既有）；audit 会写 `gate_results` 使 status 短暂
  STALE，按 F3 顺序补跑 `_stamp_verify_report` 后 `status` **PASS**（`at=2026-11-22T20:34:32`，G1–G5/G8 全 PASS，15.4 s）。
  详见 docs/41 §14。

- **P0 退役两篇 rejected 学习路线源的 94 题（生产 refresh 恢复可用）**：排查 `refresh` ABORT 的真因——线上多出的
  94 题来自两篇 `rejected` 源 PDF（`Java 后端学习路线（4w+字，超全面）.pdf` / `黑夜模式-…pdf`，都属“非内容”），
  `extract._orphan_owned_by_retired_source` 已按 stem 正确挡掉它们的 md，是线上库留着这批题。新增
  `mianjing_kb/retire_questions.py`（按 doc_hash 删 questions/FTS/向量/canonical 依赖并清空簇，默认 dry-run，
  写锁按库自动选 kb/online）+ 3 条用例。生产执行：kb.sqlite 删 94 题/94 dependents/94 variants/43 空簇；
  检索库删 94 题+94 FTS 行并清 94 条孤立向量；两篇 md 登记 `meta/skip_log.json` 的 `no_question`（G2 ③ 要求）；
  `refresh` 走 copy-vec 一次通过 → **19916 题 / 19916 向量**，G1–G5/G8 全 PASS（16.2 s 门禁、总 370.7 s，
  快照 `面经库-20261122-210830.db`），`status` PASS `at=2026-11-22T21:08:49`，待打标 334→240。详见 docs/41 §15。

- **F4 收尾：行首孤立 `**`**：`clean_question_text` 新增 `_strip_leading_marker`——文本以 `**` 开头且全文计数为奇数
  就剥掉这两个字符（`**请问执行此段代码的输出是什么？`→`请问…`、`**81、JDBC…`→`JDBC…`），代码/指针保护仍优先，
  行中/行尾孤立 `**` 不动。生产 `clean_qtext --apply` 改 15 条并定点同步线上库（含该行 FTS），`q_text` 含 `**`
  **28→13**；补 stamp 后 `status` PASS `at=2026-11-22T21:16:22`。余 13 条已分类留档：指针 2、含反引号 3、
  行中/行尾孤立 4、PDF 断字 `***作` 4。详见 docs/41 §16。

- **F6 短题过合修复（拉丁实体闸门）**：`question_freq.short_latin_conflict` 判据三条同时满足才拆——两题都含拉丁词项
  且集合不等、整串 ≤20 字符、中文 ≤6 字；全量 `cluster` 与增量 `canonical._best_existing`（新增 `titles` 映射）
  两处都过闸门，`什么是springmvc`↔`什么是spring?`（0.727）拆开，词项相同的近重复仍合。生产只读审计（19916 题）：
  簇 11054、`jaccard≥0.7` 题对 20435、同簇 20311、闸门挡下 **124**、跨簇 **0**（violators 空）。
  `canonical` 生产重建：`canon 11054 / variants 19916 / multi_doc 4551`（2.6 s），退役后 11031 → +23 簇；
  补 stamp 后 `status` PASS `at=2026-11-22T21:33:10`。取舍：精度优先，124 对里含 `finally`/`inally` 这类 OCR 截断
  近重复被拆（只影响同题频次统计，不影响检索）；`ConcurrentHashMap` 链式传递风险仍在，需“星形挂靠”结构性改造。详见 docs/41 §17。

- **原始文档小规模测试与再修 3 项**：用 5 篇 raw_docs 实跑 `chunk_v2` + 异常检测，从 100+ 异常中筛出 3 个可安全修复的真 bug（答案行以方法调用 `start()` 结尾被误判选择题空括号、`答：…` 回答行成题、`聊了聊项目；` 分号叙述行成题），TDD 修复：`_is_qline` 空括号规则排除方法调用 + 结论排除前缀补 `答：/回答：/解析：/解答：`、F5c 叙述行门补 `；/;`；028 异常 2→0、074 异常 4→3；新增 3 条回归 fixture。报告见 `docs/原始文档小规模测试报告-2026-11-22.md`。chunker 套件 141 passed，全量 pytest 728 passed / 7 skipped / 1 failed（基线无关）。
- **切题逻辑金标驱动修复（F1–F7，7 提交 `2a9a58d..21dc1d5`）**：依据人工金标 100 条样本中
  5 篇文档 20 条的复核，修复 8 类结构性错误中的 8 条（TOC 条目被当题、目录幽灵答案与真身
  并存、PDF 粘连层级节标题导致答案 bleed、面试官嵌入问句丢失 + 短标签碎片偷答案、
  编号标题无问句语义门槛把技能罗列/叙述行/列表项当题）。新增 `_toc_density`、`_toc_ghost_answer`、
  `_heading_questionish`、`hier_section` 硬边界、`last_qid` 单调推进、`RE_QUESTION_INTENT`
  补"说一下"；`_toc_mask` 窗口扫描改 H12 索引 + bisect（O(n·5000)→O(n+log n)）。
  新增 `tests/test_chunker_gold_regression.py`（每任务 TDD，先红后绿）。
  公共 API 与输出 schema 不变。20 条金标对账 8 条结构性错误全部不再复现；075 文档
  幽灵/假题 276→225；coverage 0.992→0.828 是**诚实下降**——旧值把 bleed 内容计入
  covered 虚高，层级节标题按标注口径（E_SECTION_HEADER）归 leftovers，非回归。
  全量 pytest 725 passed / 7 skipped / 1 failed（唯一失败为基线既有、与 chunker 无关的
  `test_doc_convert_isolation.py::test_hanging_file_is_recorded_and_batch_continues`）。
  详见 `docs/superpowers/plans/2026-11-22-chunker-gold-fixes.md`。

## 2026-11-20

- **切题准确率重构（D1–D3）**：`chunker` 新增题干续行回接（悬空题干 + 问句形态短续行）、
  `chunk_v2` 代码碎片出口终检（编号代码行不独立成题，内容并入父答案/leftovers）、
  大题说明行不产题 + 强提问语义编号子题不被列表状态吞掉；新增 `tests/test_chunker_accuracy.py`。
  公共 API 签名与输出 schema 不变；25 个基线语料快照零差异；测试库 A/B 验证 13 删 7 增均为预期修复。
- **review2 结构修复选择性移植（S1–S5）**：复核 `review2` 累积补丁（基线为原始上传 ZIP，
  与本仓库 lineage 不同）后，仅移植仓库缺失的 5 类结构行为：问句/任务语义优先于题号连续性、
  TOC NFKC 兼容字符与无页码变体 + 局部大纲首现屏蔽、章节标题硬边界与 coverage 扣除、
  行内粘连层级题号虚拟行拆分（span 精确）、强证据题干续行收回。引入
  `tests/test_chunker_structure_regression.py`（14 例）、`tests/test_question_quality.py`（7 例）
  与 `tests/fixtures/dev_ocr_numbered_code.md`。补丁中打标质量门禁（labelspec/verify_ledger 内联版）、
  llm_client/pilot5000/quality_rules 旧版改动**不移植**——仓库已有更新或等价实现
  （`label_quality.py`、URL 精洗、RPM 节流、行首问词守卫）。`cluster.CACHE_VERSION` 升 `v2-2026-11-20-r2`。
- **review2 移植精度回收（R5）+ 80 文档独立重放**：用 review2 附带的 `cut1000-doc-replay-stats.csv`
  对 80 篇生产 md 做只读重放（源件长度 80/80 与 zip 期一致，无漂移），发现 S1 的
  `explicit_question_heading` 把"父题下重启编号的答案要点"（`## 1、只有一个文件 dump.rdb…`
  紧跟 `## 38、…？`）误判为新题。新增 `answer_subpoint_restart` 判别（`qid<=last_qid` 且无
  问句/任务语义 → 答案小节），首个题头/顺延编号仍按 Markdown 编号题头处理。Redis 42 道
  72→50、JavaGuide 夜间模式 577→389、Java 并发合集 464→432，回收的误判题回到父答案。
  新增 `test_numbered_answer_subpoints_under_parent_are_not_questions`。`CACHE_VERSION` 升
  `v2-2026-11-20-r3`。残留：单条 OCR 粘连行（问 4 粘在问 3 答案尾，无 `## 4、` 题头）仍产
  少量碎片，属源件缺陷非系统性回归；`cut1000-regression-results.csv` 的 qid 属 zip 期 DB
  代际，与现生产库 qid 不互通，样本级状态无法逐条复核（已按文档级口径独立验证）。
- **切题样本生成工具留挡 + 新切题器口径样本流程**：新增 `scripts/make_cut1000_samples.py`
  （只读抽样：按 `q_norm_hash` 去重的切题样本 + 对应原始 Markdown 全文 + 逐题原文片段/前后文；
  CSV 公式注入防护、sha256 清单、manifest/metrics、无第三方依赖自检脚本口径）。打标审核样本
  沿用既有 `mianjing_kb/label_samples.py`（pilot100 schema）。样本数据属内部资料，落
  `<PILOT_ROOT>\build\samples`，不入仓库。新切题器口径样本流程：复制基线库到隔离副本 →
  `extract --allow-empty-overwrite` 全量重抽（清空新切题器判 0 题的旧碎片文档，保证纯新口径）→
  以重抽副本为源抽样；全程不写生产库与基线库。

## 2026-11-19

- **D-27 生产迁移完成**：生产 `kb.sqlite` 显式 apply 017（`017_label_facts_hardening`），
  再 `migrate_norm --apply`（2,299/20,010 题键变化、0 删除、11,994 映射），全量重建 canonical
  （11,074 簇 / 20,010 variants / 孤儿 0），最后 `refresh --reembed`（20,010 向量，G1–G8 PASS、
  G9 WARN）原子切换 `面经库.db`。迁移前双库备份与 old→new 快照保留在 `build/backup/`。
- **阶段 A 生产安全落地**：新增 `kb preflight` 只读基线核对（`schema_version`/迁移/完整性/关键计数）；
  `intake` 的 `hash_collision` 改为整批 `failed` 并落 `hash_collisions-<batch>.json`（双路径/双 SHA256）；
  `reconvert` 与 `purge_origin` 实际写盘接入 `kb.lock`。修复 `privacy_scan` 命中的文档绝对路径。
- **阶段 B 异常恢复与运维**：`batch_label` 只读分支改用 `mode=ro` 且不持写锁，工作文件原子写；
  `embed_questions` staging 改 run_id 标记，启动清理历史残留，活任务/清理失败一律中止；
  `refresh` 每次构建写 `build/manifests/refresh/<build_id>.json`，发布后当前授权标记 consumed，
  `--swap-only` 只认 pending 当前清单。
- **阶段 C RAG 质量**：新增 `eval/golden_query_schema.yaml` 与 50 条 `eval/golden_queries.yaml`
  （首版候选 `reviewed: false`，待人工审核）；`eval_retrieval` 新增 Recall@5/MRR@10/nDCG@10/
  无答案误命中率/分主题召回率与 `--golden`/`--report`；`refresh` 新增 G9 软门（未审只告警，
  审核后 Recall@5 低于 0.10 判 FAIL）。`search.rag_contexts` 增加精确 + 同簇软去重、来源聚合、
  `max_context_chars=6000` 全局预算并保留 `q_key`/来源。新增 BGE 单元契约测试与真实模型夜间集成
  工作流（`.github/workflows/bge-integration.yml`，模型缓存 + `RUN_BGE_INTEGRATION=1`）。
- **5,000 题预生产一键试跑**：新增 `mianjing_kb/pilot5000.py`（`prepare`/`run`/`report`）
  与 `scripts/pilot5000.ps1`，以 `<PILOT_ROOT>\config.json` 为唯一配置入口；`prepare` 只读生产库、
  SQLite Backup API 复制副本并按目标题数估算抽 121 文档（4,544 题），`run` 串起
  extract→canonical→refresh→检索冒烟/评估，`--with-label`/`label` 追加 100 题打标冒烟。首轮
  副本实测 refresh PASS（4,544 题 / 4,544 向量）。新增 `tests/test_pilot5000.py`。同时更新
  `docs/35` 口径（按目标题数截断，topic 为空不做分层）。
- **5,000 题预生产方案 + 标签数据结构复核**：新增 `docs/35`（切片/配置/执行/校验，明确只能影子跑）
  与 `docs/36`（12 个一级领域、稳定 code、7 题型、3 难度 band、quality_state/flags 拆分、
  增量迁移 018 与双写方案）。结论是标签 v2 落库前不跑 5,000 全量打标。
- **关键技术决策 ADR 冻结**：新增 `docs/34-关键技术决策ADR-2026-11-19.md`，把外部建议 D-01～D-11
  正式编为 D-27～D-37（避免覆盖既有 D-01～D-26）。覆盖生产迁移门禁、文件锁、hash_collision、
  staging 清理、发布 manifest、Golden Query、RAG 去重/预算、BGE 集成回归；D-27 已于 2026-11-19
  完成生产 017/qnorm/canonical/检索重建。
- **question_freq 归一器 v2 + 迁移工具**：NFKC 后做代码符号语义映射（`C++`/`C#`/`&&`/`&`/`i++`/`++i`），
  CJK 清洗范围扩到扩展 A/兼容区；`config.NORMALIZER_VERSION="nfkc-clean-v2"`。新增
  `mianjing_kb/migrate_norm.py`，dry-run 出 old→new 快照，`--apply` 同一事务更新 `questions` 与
  `label_facts`，同文档新 hash 碰撞按答案最长保留；生产 dry-run 2,299/20,010 条 hash 变化、0 删除。
- **近重复聚类替换 LSH**：`question_freq.cluster` 与 `canonical.attach_incremental` 改用 2-gram 倒排 +
  前缀过滤 + Jaccard 精确判定，去掉 SimHash 16bit 分带/汉明前置过滤；`--dist` 仅保留兼容。
- **抽取器加固**：PDF `get_text(sort=True)`；DOCX 保留 `w:br`/`w:tab` 与 `w:numPr` 自动编号；Word COM
  禁宏/关提示/只读打开参数/失败重试并抛异常；`extract.MIN_NORM=4`；`split_qa` 标 DEPRECATED。
  question_freq CLI 排序新增 `n_collections`，与 canonical witness 的 distinct collection 口径统一。
- **label_facts 加固（主键不变）**：保留 `q_norm_hash`，不迁 `q_key`；017 迁移补唯一索引、
  `normalizer_version`、`q_norm_sample`、`source/labeled_at/confidence`，`merge` 写归一版本与题干快照；
  同一归一题干跨文档共享标签，`extract.store` 重挂逻辑不动。按决策纪要未建 `label_overrides`：
  生产 `label_facts` 0 行、重复 0、跨 topic 冲突 0；冲突量上来再单独建表。
- **chunker v2 召回修复**：`extract.text_of` 保留 `## 2.`/`问题N`/`一、` 等结构性标题、只对非题目型
  PDF 断句标题去 `#`；`_match_question` 先剥整行粗体；推广过滤改成强特征直剔/弱词仅在不像题目时剔；
  水印候选排除 `答案：/优点：` 等冒号标签；页码/OCR 分页标记不消费 prev_blank，标题/文档头视为块边界；
  答案内冒号小节与不足 6 个归一化字符的碎片不另起题；`chunk_v2` 用 `split_long=False` 保持
  完整块与 a_segs，长答案 span 不再错位；`_HAN` 扩到 1–99，`问题二十一` 不再得 qid=0。
- **extract 数据安全修复**：`purge_orphans` 仅基于完整题池键集合；`--limit`/增量/报错超阈值
  时跳过清理；每篇文档用 `SAVEPOINT extract_one` 独立提交，单篇失败不再中断整批；空结果且
  已有旧题时默认保留并记 `empty_preserved`，新增 `--allow-empty-overwrite`。
  `doc_pool` 的源 rel 改由 `source_documents.dir_path + file_name` 生成，排除规则同时校验
  源 rel 与 md rel；非内容池源留下的 md 孤儿不再重新进池。文本读取统一走 `kb/textio.py`
  （`utf-8-sig → gb18030 → utf-8 replace`）并做 NFKC；标题剥离逐行处理并跳过代码围栏。
  `MIN_CHARS` 与 `gate.TH_MIN` 统一为 `config.TEXT_MIN_CHARS=100`；`--stats` 只读且
  `freq_top10` 显式排序；`--plan/--dry-run` 不再写 `md_identity_report.json`。
- **canonical variant_id 改稳定键**：`variant_id = sha256("variant:" + q_key)[:16]`，seq 移位
  不再改变变体身份；新增 `normalize_variant_ids` / `prune_orphan_variants`，增量 attach 与
  `--apply-candidates` 先清理历史 `(doc_hash, seq)` ID 与 q_key 已消失的变体；孤儿 md 的
  `doc_meta` 统一归到 `md-orphan`，避免按 doc_hash 虚高见证数。
- **T30 门禁结论前置到抽题**：`gate --audit` 把三态报告映射为 `gate_results` 四态
  （`pass/low_cjk/garbled/non_content`）并同步 `source_documents.gate_result`；`extract` 在
  `doc_pool` 后按 `doc_hash` 过滤，只抽 `pass`，`skipped_gate` 按四态计数，新增
  `--require-gate`（无台账也跳过）。全量 `purge_orphans` 仍用过滤前身份池，避免门禁跳过误删旧题。
- **gate.py 静默误判修复**：报告先落盘再写库；`--strict` 在真覆盖或异常率超限时返回 1；
  `--audit`/`--md-dir` 互斥；哨兵全 MISS 触发防护失败；`run_audit` 统一走 `resolve_md`
  （按 `doc_hash` 前 8 位选变体，通用同名文件只允许同主题目录或含 doc_hash 才绑定）；
  `collisions_of` 过滤缺失产物、按 rel 去重、改用行内 `doc_hash`；`read_text` 改为
  `utf-8-sig → gb18030 → replace` 并记录实际编码；长度/CJK/异常字符按可见字符统计，
  去掉分页标记/代码围栏/Markdown 噪声；白名单放行 emoji/希腊/假名/CJK 扩展，单列
  `U+25A0–25FF` 方框乱码；`fixed` 改为实际 NFKC 改写数；修 `md_path_for` 带点 stem 截断、
  `md_index` 大小写、`gate_results` stale 清理、`pix_fp` 增加 `page_count`。
- **文档同步**：`docs/19` 增 T30 门禁前置节点与四态映射；`docs/33` 更新 gate/extract
  CLI、模块职责、`gate_results`/`source_documents` 数据表与已知边界；`docs/22`、`docs/32`、
  `docs/项目审核报告/待办清单-2026-11-19.md` 同步 T30 状态。
- **canonical 数据安全与增量修复**：增量候选只更新 `pending` 行，`approved/rejected` 不再被
  重置；全量重建保留 `merge_candidates`，`canonical_id` 按成员重叠粘性绑定并回写旧 ID；
  增量默认阈值对齐全量 `--jac 0.7`（0.65–0.7 候选），新增 `--candidates/--approve/--reject/
  --apply-candidates` 消费链路；variant_id 冲突显式替换并清理旧 dependent；修正
  created/attached 计数、单例判定、topic 多数票与 collection 归一化；gram/simhash 预计算 +
  LSH 前置过滤；dry-run/stats 改只读，增量 dry-run 在内存副本上计算，不再申请写锁。
- **intake 判重顺序修复**：目录/文件显式排序，正式区整体优先于 `99-重复文件待删`，同一
  SHA256 不再由 `os.walk` 首次命中决定身份；新增隔离区先扫描的回归测试。
- **pipeline 失败传播**：intake/classify/ingest_queue 任一阶段失败即停并返回 1，不再把
  子进程失败吞成成功。
- **CI 与 CLI 编码收口**：GitHub Actions 的 checkout/setup-python 升到 Node 24 版本
  （`actions/checkout@v5` / `actions/setup-python@v6`）；Windows job 强制 `PYTHONUTF8=1` /
  `PYTHONIOENCODING=utf-8`。新增 `kb/stdio.py`，所有 CLI 入口在打印前把非 UTF-8 的
  stdout/stderr 重配为 UTF-8，修复重定向输出时中文 JSON 触发 `UnicodeEncodeError`；
  `demo` 子进程仅设 `PYTHONIOENCODING`，不再开启 UTF-8 mode。`eval_cluster` 在未配置
  `BUILD_DIR` 且未传 `--out-md` 时明确 exit 2，不再对占位路径 `mkdir` 抛 WinError。
- **代码地图与流程回写**：新增 `docs/33-代码地图与维护索引-2026-11-19.md`（分层 / 36 个 CLI 命令 /
  模块职责 / 数据表 / 测试地图 / 改动决策表）；`docs/19` 同步到 T29/T31/T22 代码现状（题行 20,010、
  检索库 17:55、G1–G8、`refresh` 题集指纹、`vec_meta`/`question_tags`、`kb status`/`manifest`），
  T22 明确为“代码已下沉、生产未打标”，不再写成未实现；`docs/29` 的 `schema_version`
  由 15 条改为实际 16 条（001–016）。
- **T31 `kb status`**（`fde9542`）：只读汇总源状态、产物/待抽题、题与标签覆盖、检索库向量/标签行、
  门禁报告指纹是否过期、99 区结果、写锁与最近批次；`kb status --json` 可脚本消费。门禁报告
  与当前 kb/面经库大小+mtime 不一致时标 `STALE`，不重跑门禁。
- **T1+T22 检索过滤下沉**（`e962b94`）：`vec_questions` 增 `topic/qtype/difficulty` vec0 metadata，
  `--topic/--qtype/--difficulty` 在 KNN 阶段过滤；检索库 `questions` 下沉 `difficulty/tags_json/
  position/quality`，新增 `question_tags(qid,tag,tag_norm)` 索引；`search` 增
  `--difficulty/--position/--quality/--tag`（多 tag 为 AND）。G4 校验 vec 元数据逐行一致，
  旧裸表 FAIL 要求 `--reembed`。
- **T29 稳定键与增量**：迁移 `016_stable_question_keys` 增 `questions.q_key` 唯一索引
  （`(doc_hash,q_norm_hash)` 重复题按答案最长保留，生产 20,984 → 20,010），`question_variants`
  增 `q_key`，新增 `canonical_dependents` / `merge_candidates`；`extract` 同步去重。
  `canonical --incremental` 实现 0.92 吸附 / 0.85–0.92 候选 / 新簇三路，只重算受影响 witness；
  （2026-11-19 后续已统一为全量 `--jac 0.7` + 0.65–0.7 候选，见顶部“canonical 数据安全与增量修复”）
  `manifests.py` 提供 `kb manifest --list / --rollback [--apply]`。`refresh` 增题集指纹：
  自动拷贝前校验 `vec_meta.question_set_hash`，结构/指纹不匹配自动重嵌入，`--copy-vec` 显式失败即止。
- **待办收口（T6 / 遗留两项）**：`skip_log` 明确留在 `meta/`、个人数据永不入库；G1 对
  `duplicate_of` 增加目标存在性回查；`cluster --lsh-recall-sample N` 抽样暴力比对测候选召回
  （生产抽 30 条、227 真匹配，召回 1.0）。
- **自审复核修复（c09f6cc 后）**：`--no-cache` 不再清空缓存；`--limit` 在全量结果不存在时也不占用
  `cluster_result.json`；抽取任一件失败时结果标 `complete=false/failed=true` 并另写
  `cluster_result_incomplete.json`；G4 的 `questions_fts` 缺失/损坏改为 FAIL 而非抛栈；
  G1 精确映射按目录+base_stem 收敛 `__hash8` 后缀；skip 模板补齐原因枚举并注明个人数据永不入库。
- **cluster 99 区 gate 收紧**：文件级 `strong` 需每条 99 题直接匹配池题（≥0.92，不用 single-linkage
  传递）、池样本账本状态合法、单向答案覆盖、匹配占比 ≥90% 且答案/文本覆盖达标；其余 `manual`。
  缓存 key 带版本、失败不缓存、Word 锁文件跳过、`--limit` 结果标 `complete=false` 并写独立文件。
- **verify_ledger 复核修复**：G5 空 `src_path` 不再被 `Path("")` 判成存在；G4 向量表在但扩展不可加载
  改 FAIL；G6 schema FAIL 归硬门；skip_log 原因白名单；G1 优先精确源→md 映射；G6b 样本下限 50、
  weak topic 最少 5 条；报告绑定 db 指纹；backfill_plan 只收 G1/G2。
- **检索库重建收口**（`e22108b`）：`refresh._counts()` 查向量前加载 `sqlite-vec`；
  失败 summary 增加 `gate_fail_samples`；`refresh --reembed` 在影子库上过 G1–G8 后原子切换
  `面经库.db`，题/向量同数。
- **全量重跑与基线**（`d443669`）：`extract` 单身份重抽、`canonical` 全量重聚簇，`docs/29` 整体重写，
  新增只读 `baseline_stats.py` 复算基线。
- **P1-6 文档口径收口**（`9f28957`）：R1/R2/R3 全部归档、`docs/32` 成唯一口径索引；
  `kb` / `online` 双写锁；`build_db` 默认拒绝直跑；新增 `rehearse_migrate.py` 迁移预演。
- **Q-2 / Q-3**（`8463267`）：见证数改按 distinct `collection`；`document_products` 产物台账、
  `processing/processed` 状态、`extract --incremental`。
- **T27**（`413b3e2`）：题簇成对评测 P/R/F1、阈值扫描、题长/答案/coverage 质量指标。
- **P0-1**（`082e244`）：题池只出源身份，镜像题行清零，G8 专查双份残留。
- **T16**（`ba4b97b`）：Word 转换改为逐件子进程 + 硬超时，`kb/proc.py` 与 D-24 四层契约。
- **版本入口收敛**（`830af77`）：R1/R2 归档，`19`（流程）/`29`（数字）唯一化。
- **LLM 密钥脱敏**：`llm_client.scrub_secret()` 在 HTTPError / URLError / 重试汇总出口统一清洗
  `LLM_KEY`、`sk-*` 与 Bearer 头；新增回归用例。
- **purge_origin 哈希校验**：短指纹只用于定位行，是否“已收入”必须有**完整 sha256** 相等；
  短指纹撞车时拒绝删除。
- **工程化补齐**：`pyproject.toml`（`kb` console script、可选 `dev` 依赖）、GitHub Actions
  `windows-latest` × Python 3.11/3.12（ruff + pytest + 隐私门禁 + demo）、`requirements.txt`
  `pywin32` 条件依赖；删除易漂移的 README 统计数字，改由 `verify_ledger --docs`（G7）校验。

## 2026-11-17

- **T11–T19 落地**（`e027d7c`）：分块提交、事件表、状态常量、迁移事务、写锁、转换器入仓、G5 历史校验。
- **包名 `tools` → `mianjing_kb`**（`99791b3`）：统一包入口，脚本不再依赖仓库根目录的相对导入。
- **评审修复**（`6a7fb68`）：wlock 释放与半写宽限、G5 裸目标歧义、doc_convert 逐件提交、
  intake `*_from` 记旧路径、测试导入包化。

## 2026-11-16

- 首轮语料整理与方案定稿（R1），原始记录见 `docs/整理报告-2026-11-16.md`。
