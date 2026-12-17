# 面经 RAG 四仓契约（正本，`schema_version: "1"`）

本目录是契约 1–4 的**字段正本**（由 `mianjing-kb` 拥有），对应方案 `2026-12-17-面经RAG-234串联方案-v4.md` §3。

| 契约 | 文件 | 产出方 | 消费方 | 示例 |
|---|---|---|---|---|
| 契约 1 语料投递台账行 | `contract-1-staging.schema.json` | `kb-tools` | `mianjing-kb`（`kb intake`/人工排查） | `examples/contract1_staging_manifest.jsonl` |
| 契约 2 检索候选 | `contract-2-retrieval.schema.json` | `mianjing-kb`（`search --format rag`） | `localrag`、S3a `ask` | `examples/contract2_retrieval.json` |
| 契约 3 带引用作答 | `contract-3-answer.schema.json` | `localrag`（S3a 脚本 / S3b `POST /answer`） | 调用方 / 评测 | `examples/contract3_answer.json` |
| 契约 4 修复导入包 | `contract-4-import-pack.schema.json` | `mj-chunk-repair`（`out/import_pack/pack.json`） | `mianjing-kb`（`kb import-pack`） | `examples/contract4_pack.json` |

## 治理规则

1. `schema_version` 固定为字符串 `"1"`。任一端读到不匹配的 `schema_version` 一律 **fail-closed 拒收**，不做兼容猜测。
2. 字段正本只在 `mianjing-kb/docs/contracts/` 修改；改字段 = 升 `schema_version` 并同步四仓 fixture。
3. 四仓 fixture 位置及测试：
   - `kb-tools/tests/fixtures/contract1_staging_manifest.jsonl` + `kb-tools/tests/test_contracts.py`
   - `Infra-work/tests/fixtures/contracts/contract2_retrieval.json`、`contract3_answer.json` + `Infra-work/tests/test_contracts.py`
   - `mj-chunk-repair/tests/fixtures/contract4_pack.json` + `mj-chunk-repair/tests/test_contracts.py`
   - `mianjing-kb/docs/contracts/examples/` + `mianjing-kb/tests/test_contracts.py`（校验本仓示例 + 通过 `CONTRACT_REPOS_ROOT` 定位兄弟仓 fixture 互解析；兄弟仓不在时该项 skip）
4. 严格校验（S1 修订）：所有对象均 `additionalProperties: false`，**多余字段、非法枚举、缺失必填字段都必须失败**。v1 内不保留“忽略未知字段”的宽松兼容；新增字段 = 升 `schema_version` 并同步四仓 fixture。

## 契约 1 语义补充

- manifest 文件位置：`31-收件箱/.kb-staging/manifest.jsonl`，UTF-8，每行一条 JSON（JSONL）。
- `action` 枚举：`staged`（首次投递）、`renamed`（同名异内容，目标加时间戳后缀，`renamed_from` 必填）、`skipped_duplicate`（已有同 sha256 内容，跳过不复制，`staged_path` 指向已存在文件）。
- `assets_dir`：带随行资源的 md 必填（如 `notes.assets`，与 md 同级复制）；无资源时为 `null` 或省略。
- `sha256` 是小写十六进制 64 位，源文件整文件哈希；`staged_at` 为带时区的 ISO-8601。

## 契约 2 请求参数与语义补充

调用：`python -m mianjing_kb.search --format rag --limit <k> --max-context-chars <n|none> --max-answer-chars <n> -- "<问题>"`

- `--limit` 默认 10；`/answer` 用 20（可调 20–30）。
- `--max-context-chars` 默认 6000（旧行为）；`none` = 不做字符预算，响应 `max_context_chars: null`、`context_chars` 仍为实际上下文字符总数。
- `--max-answer-chars` 默认 800；`0` = 不截断单条答案。
- `contexts` 数组顺序即排名，**无 score/rank 字段**。
- `insufficient` 三态：`true` 判过且不足 / `false` 判过且足够 / `null` 没判过。
- `answer_source`：`""` 源文档答案 / `llm` 本地模型补答（不保证事实性）/ `llm_refused` 模型曾拒答。
- `contexts[].chars` 仅在做了字符预算（legacy 模式）时出现。

## 契约 3 语义补充（S1 冻结澄清）

- 顶层 `answer_basis`：有引用时按 citations 的 `answer_source` 汇总——全为 `""` 或 `llm_refused` → `"source"`；全为 `"llm"` → `"llm_only"`；其余混合 → `"mixed"`。**无引用（提前拒答）时为 `null`**，不靠模型自述。
- `refused: true` 时 `refuse_reason` 按优先级取第一个：`insufficient` → `rerank_low` → `grounding_fail`；未拒答时为 `null`。
- `grounding` 字段沿用 `GroundingReport.as_dict()`；硬项 `no_citation` / `unknown_ref` / `echoed_instruction` 命中即 `grounding_fail`（严格拒答）；`number_not_in_context` 默认仅记 warn，可由 `grounding_number_strict=true` 升级为硬项。
- `citations` 只列实际送入模型的 context，`n` 从 1 连续递增；`rerank_score` 在 rerank 降级直通时为 `null`。
- `diagnostics` 固定含 `retrieval` / `rerank` / `budget` / `grounding` 四块（字段见 schema）。
- 失败响应不套本契约：retriever/rerank 故障沿用 localrag 统一错误体（HTTP 503 `DEPENDENCY_DOWN`，带 `stage`）。

## 契约 4 语义补充

- `pack_id` 算法（冻结）：对 `ops` 数组做规范化 JSON——`json.dumps(ops, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`，UTF-8 编码后取 sha256 十六进制，前缀 `sha256:`。同内容同 id。
- 5 种 op：`insert` / `update` / `replace` / `split` / `retire`。`old_q_key` 与 `doc_hash` 均为 16 位小写 hex；`q_key` 形如 `<doc_hash>:<q_norm_hash>`。
- 新题身份（`q_norm_hash` / `q_key`）一律由 `mianjing-kb` 现算；包内若带 `q_key` 仅用于校验，不一致判该 op 无效。
- `split` 若某新题算出的 `q_key == old_q_key`，该条按 `update` 语义保留旧键、不抑制旧键。
- `retire` 不要求 `source_batch`；其余 op 必须带 `source_batch`（`mjrepair-fill` / `mjrepair-repair`）。
- 重复导入：`pack_id` 已成功应用则整包跳过（幂等）；默认整包单事务，任一 op 失败整包 ROLLBACK；`--skip-bad-rows` 才允许部分提交。
- `carry_overlay_to` 用于 `replace/split/retire` 时显式把旧 q_key 的 `answer_overlay` 迁移到指定新 q_key；缺省不自动迁移，只出孤儿报告。

## 变更记录

- 2026-12-17：S1 冻结 `schema_version: "1"`；落盘契约 1–4 JSON Schema、四仓 fixture 与校验测试；澄清契约 3 无引用时 `answer_basis: null`、契约 1 增加 `schema_version` 字段。