# mianjing-kb

面经 / 题库知识库管线：**接入 → 分类 → 切题 → 建库 → 混合检索**，附质量门禁与人工复核链路。

仓库只放可版本化的代码、规则与文档；语料原文、SQLite 库留在本机语料根（已被 `.gitignore` 排除）。

**平台现状：仅在 Windows 上实测。** 核心管线（intake / classify / chunker / build_db / search）理论可跨平台，
但 CI 只在 `windows-latest` 跑（`.github/workflows/ci.yml`，Python 3.11/3.12）；`.doc` 转换与 OCR
依赖 Word COM、PaddleOCR-json，仅 Windows 可用。

## 安装

```powershell
python -m pip install -e ".[dev]"             # 运行时依赖 + 开发门禁（pytest / ruff / pyflakes / openpyxl），顺带装出 `kb` 入口
python -m pip install -r requirements.txt     # 等价的清单式安装（CI 的 linux-deps 用它验证依赖可解析）
```

两份清单（`requirements.txt` 与 `pyproject.toml` 的依赖 + `[dev]`）必须一致，由
`tests/test_dependency_manifest.py` 强制校验。

Python ≥ 3.11。OCR 不是 pip 包：需另装 [PaddleOCR-json](https://github.com/hiroi-sora/PaddleOCR-json) v2.1.5，
并用 `KB_OCR_ENGINE_DIR` 指向包含 `PaddleOCR-json.exe` 的安装目录。

## 快速上手

```powershell
kb demo                                  # 用 examples/demo_corpus 的合成语料跑通「接入→分类→切题→检索」，不碰生产库
kb intake --db build\kb.sqlite           # 登记 + sha256 判重（新增/重复/移动/改名/隔离）
kb classify --db build\kb.sqlite         # 规则判类 + 近邻投票；--redo 改规则后重判
kb gate --md-dir "%KB_CORPUS_ROOT%\20-题库MD" --db build\kb.sqlite   # 文本质量三态门禁
python -m pytest tests -q                # 全量测试（含 e2e demo、聚类对抗、高危工具守护）
```

改动切题器/抽取口径后，两个只读门禁必须先跑（都不写库）：

```powershell
python -m mianjing_kb.chunk_regress --check   # 切题回归：原始 md 与生产链路双口径，丢题/新增弱题/structure_loss 即 FAIL
                                              # 弱题、probe、答案吞行、答案串题（a_bleed）一律只许减不许增
                                              # --meta 读 eval/chunk_regress/docs_meta.json 的分层与重复对标注（可选）
python -m mianjing_kb.verify_ledger           # G1-G8 + G10 台账核账：题数、向量、标签行、键一致性、空答案率，硬门禁 FAIL 非零退出
```

`kb --help` 列出全部子命令（`kb list` 是同一份映射表）。需要真实语料时先设环境变量：

```powershell
[Environment]::SetEnvironmentVariable('KB_CORPUS_ROOT','<CORPUS_ROOT>','User')
[Environment]::SetEnvironmentVariable('KB_OCR_ENGINE_DIR','<OCR_ENGINE_DIR>','User')   # 只跑 OCR 才需要
```

在线 LLM：`LLM_PROVIDER=online` 时，题库内容默认不会发送到外部服务。确认数据授权与服务商条款后，还需显式设置 `LLM_ALLOW_CONTENT_UPLOAD=1`；发送前会执行规则脱敏，但规则无法识别所有无标签姓名/住址。

外发边界按**实际地址与端口**判定，不看 `LLM_PROVIDER`：只有 Ollama 默认端口 `11434` 的回环端点默认算"本机"。本机端口转发/隧道（`ssh -L`、clash 的 `127.0.0.1:7890`、本地反代到公网）同样是回环地址，会被按远程处理——需要 `LLM_ALLOW_CONTENT_UPLOAD=1` + 脱敏 + 预算守卫；确知对端是本机进程时设 `LLM_TRUST_LOOPBACK=1` 恢复本机待遇；`LLM_TRUST_LOOPBACK=0` 是严格模式，连 `11434` 也不信（防 `ssh -L 11434:…` 把默认端口转发出去）。

`batch_label --budget` 是软预算：达到阈值后停止提交新请求，但会消费已在途任务的结果，因此实际费用可能超过阈值，最大额外暴露取决于并发数和单请求成本。**缺省不设上限**（本地回环不产生费用）；远程端点必须显式给（`--budget 2`），否则 `require_remote_budget` 直接拒跑——不再有"默认 10 元静默生效"。失败/重试的尝试没有 `usage`，按本轮平均用量保守补账（输出里的 `unaccounted_attempts`）。

未设时工具直接报路径不存在（快速失败，不会乱读别的目录）。其余可覆盖项：
`KB_BUILD_DIR` / `KB_DB` / `KB_META_DIR`。文档里的 `<CORPUS_ROOT>`、`<REPO_ROOT>` 等都是占位符，
对应关系见下表。

| 占位符 | 环境变量 | 含义 |
|---|---|---|
| `<CORPUS_ROOT>` | `KB_CORPUS_ROOT` | 语料根（必填） |
| `<ANNOTATION_XLSX>` | `KB_ANNOTATION_XLSX` | 标注母版 xlsx（`gen_answer_baseline.py` 用） |
| `<OCR_ENGINE_DIR>` | `KB_OCR_ENGINE_DIR` | PaddleOCR-json v2.1.5 安装目录 |
| `<BUILD_DIR>` | `KB_BUILD_DIR` | 台账 / 库 / 日志目录 |
| `<REPO_ROOT>` / `<PYTHON_HOME>` | — | 仓库根 / 解释器（叙述用） |

## 隐私与路径约定

公开仓库**不写本机绝对路径**和任何个人信息：命令示例里的盘符路径一律换成本表占位符
（`<REPO_ROOT>`、`<CORPUS_ROOT>`、`<BUILD_DIR>`、`<PILOT_ROOT>`、`<PYTHON_HOME>` 等）。
私有分支也尽量用占位符，只在必须描述真实布局时才写具体目录。

门禁两条：CI 每次跑 `python -m mianjing_kb.privacy_scan`（已跟踪文件全扫）；本机可装推送前钩子：

```powershell
pwsh -File scripts/hooks/install.ps1 -Python <PYTHON_HOME>\python.exe
```

钩子命中即阻断推送（`exit 1`），确需临时跳过用 `git push --no-verify`。合成测试数据确有需要时，
可在该行末尾标 `privacy-scan: allow` 逐行豁免，不要整文件放行。**豁免只在 `tests/`、`docs/`、
`eval/` 或 `.md` 文件中生效**：产品代码（`mianjing_kb/`、`scripts/`）里出现该标记直接判命中
（`allow_outside_scope`），避免"加一行注释就让门禁变绿"；豁免行总数计入 `--json` 的
`allow_lines`，CI 可据此设上限。

## 文档

**先看 `docs/README.md`（文档索引：哪份现行、哪份历史、每个数字属于哪个时点）。** 常用入口：

- `docs/32-当前口径总表-2026-11-19.md` — **唯一口径索引**（方案 / 门禁 / 阈值 / 基线 / 稳定键 / 未实现清单）
- `docs/33-代码地图与维护索引-2026-11-19.md` — **代码地图**（分层 / CLI 命令 / 模块职责 / 数据表 / 测试 / 改动决策）
- `docs/19-功能流程图.md` — 现状流程唯一入口（11 张 Mermaid 图，不另设文字流程）
- `docs/29-数据基线与统计口径-2026-11-19.md` — 现行数据基线（快照时间 + 统计 SQL；不手改数字）
- `docs/27-方案与流程评审-2026-11-19.md` / `docs/28-六阶段流水线与编排层设计-2026-11-19.md` — 方案缺陷与六阶段编排层
- `docs/00-决策记录.md` — 关键取舍（含"仓库放在 vibe-work 下"的偏离说明 D-09）
- `docs/04-工具链SOP.md` — 日常操作手册
- `docs/22-工程细节.md` — 完整目录、与语料内既有管线的分工、未实现清单
- `docs/CHANGELOG.md` — 工程变更日志（按日期，不写会漂移的数据快照）
- `docs/项目审核报告/待办清单-2026-11-19.md` — 外部 review 意见的落地台账

`docs/archive/06-部署方案_v2-R3.md` 已归档，只作版本留痕，不再是执行入口；
现行方案口径以 `docs/32` 为准。

## 许可

源码与文档按 MIT 授权，见 `LICENSE`。仓库**不包含**任何面经 / 题库原文及其派生数据：
语料、SQLite 库、`meta/skip_log.json`（含来源文件名的语料清单）都在本机并被排除；
`meta/skip_log.example.json` 只是无来源信息的模板。文档中出现的书名、题目版权归原作者，
仅作工程说明，不构成转载。
