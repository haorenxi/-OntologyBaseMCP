# 分支机构经营评价本体：I8.2.2 通用部署交付

本发布包以 **标准 MCP stdio** 为接口，不依赖 DeerFlow、Cline 或特定编排器。业务范围保持分支机构经营评价，不新增金融风控或其他业务包。服务版本 3.9.14-i822-business-context（21 个工具）。本体知识版本不变。

## 1. 包的组成与边界

- `project/`：86 个基础文件，全部业务及校验本体、G2/G3/G4/G5、本地 MySQL 资源适配、历史兼容评价能力、独立审核应用及 Cline 兼容规则。运行入口始终是 `project/本体/performance_mcp.py`。
- `database_demo/`：现有 D1.2 八张业务表的建表脚本及 D2 仿真数据（与指标 ID、公式无耦合）。仅供新空库初始化，不是实际企业数据，不会在启动时自动导入。
- `smoke_test.py`：标准 MCP 客户端验收，默认验证工具列表、知识查询、子图、校验目录、组合分析入口、归档业务知识分组及历史回溯（临时独立证据库）；`--mysql` 只读取 Schema，不计算或读取明细，不启动模型。
- `verify_release.py`、`RELEASE_MANIFEST.json`：交付文件摘要检查；摘要不是数字签名或企业业务批准。清单记录所有基础文件的原始摘要；发布副本仅去除 README 历史章节和增加通用 stdio 配置输出模式，其他业务知识及运行实现原样保留。
- 不分发：历史证据库、审核回执、执行授权、用户配置、模型/数据库密钥、开发增量包、缓存和旧测试夹具。旧年度评价/规格API的 TiDB 兼容模块仍在，但不意味着 MySQL 已承接这些旧通道。

## 2. 新环境准备

完整解压整个 ZIP；不要只复制 performance_mcp.py。进入 ZIP 解压根目录，先在目标系统可用的 Python 3.13 环境执行：

```text
python -B -X utf8 verify_release.py
python -m venv .venv
```

Windows PowerShell 激活：`.\.venv\Scripts\Activate.ps1`；Linux/macOS shell 激活：`source .venv/bin/activate`。若目标环境已经有专用解释器，可直接用该解释器替代 venv。安装依赖：

```text
python -m pip install -r project/requirements-mcp.txt
python -B -X utf8 project/deployment_config.py check
```

依赖表包含 Windows 专用 pywin32 标记；若缺 `pywintypes`，在目标解释器安装 pywin32。检查器是本地前置检查，不代表客户端握手、MySQL 或模型鉴权成功。依赖文件并非完整锁定的离线 wheel 仓库；目标环境需能安装依赖。Linux/macOS 未在本次 Windows 环境实测。

## 3. 标准 MCP 接入（任意 MCP 客户端）

在实际要运行 MCP 子进程的环境、使用选定 Python 执行：

```text
python -B -X utf8 project/deployment_config.py stdio-entry
```

结果是 `command`、`args`、`env` 三个字段：目标机器解释器绝对路径、正式入口绝对路径与非敏感环境变量。将这些字段按实际客户端的 stdio 配置格式设置；客户端的 JSON/YAML 外层结构由客户端决定，不是 MCP 协议本身。`cline-entry` 仍兼容旧 Cline 单服务条目。生成结果不含密码，请通过目标客户端的安全本地配置注入 `MYSQL_PASSWORD`，不要把密钥写入发布包或提交版本控制。

- `BRANCH_DATA_SOURCE=MYSQL_LOCAL`，`MYSQL_HOST=127.0.0.1`，`MYSQL_PORT=3306`，`MYSQL_DATABASE=branch_performance_demo`，`MYSQL_USER=ontology_reader`。非默认库/用户/端口可使用 `--mysql-database`、`--mysql-user`、`--mysql-port`；禁止使用 root 账号。
- `G3_EVIDENCE_DB` 默认指向解压项目根目录 `g3_evidence.sqlite3`（绝对路径）；需要持久化、合法可写的父目录。首次 DISCOVER 创建新证据库。不要自动复制历史授权；若需历史另行审核、备份迁移。
- MCP 进程所在运行环境必须同时能访问指向自己的 MySQL 回环地址。容器内的 127.0.0.1 不是宿主机；不能直接把当前数据库地址改成远程 IP/服务名，因为已有适配器明确限制本地回环。若客户端以容器运行而 MySQL 在宿主机，需另行选择受控部署拓扑（同一适用网络命名空间或另行设计安全远程通道），先确认实际架构；不开放匿名 HTTP、不扩大数据库访问权限。
- 本版本只交付 stdio，不宣称已支持 Streamable HTTP/SSE。如后续需要远程 MCP，另做通用传输与身份授权层，保留相同知识和工具契约，不为某个平台创建专用业务本体。
- DeerFlow 可作为首个另行验收的宿主；具体配置取决于实际版本、宿主/容器与 stdio 支持情况。不要照搬 Cline 的外层配置，不把 DeerFlow 路径写入项目。先执行中立 smoke test，再在目标平台验证工具发现。

## 4. 可选 MySQL 初始化

现有库已有这八张表和数据，则跳过本节，不要重复执行。新空库由有权的管理员创建 `branch_performance_demo`（UTF-8 utf8mb4），检查为空；在 MySQL 客户端按顺序执行 `database_demo/01_create_tables.sql`，核验八张表为空；再执行 `database_demo/02_load_demo_data.sql`。发生错误停止检查，不盲目重跑，不修改现有库。两份 SQL 固定使用该演示库；如果使用其他库名先由管理员审核脚本的 USE 语句。使用只读运行账号，仅授予这个业务库需要的 SELECT 权限，密码自行设置；管理账号从不进入 MCP。脚本没有 DROP 或自动账户配置。演示数据为仿真，含 2024 年末基线、2025 年及 2026 年一季度；不要称作真实经营记录。

## 5. 独立验收

```text
python -B -X utf8 smoke_test.py
python -B -X utf8 smoke_test.py --mysql
```

第一条不访问数据库/模型；第二条本地交互输只读密码、只验 Schema。演示库预期 8 表 62 字段。随后由目标宿主完成语义分析、计划与证据保存；如做数值任务，在同一目标环境将终端 G3_EVIDENCE_DB 设置为服务实际使用的证据库，再从 `project/本体` 使用同一 Python 运行 `-m semantic_analysis.plan` 的 confirm/authorize 命令。授权必须由实际人员交互完成，不能由 Agent 自动代填。

## 6. 通用应用规范与可选独立审核

开放式分析优先使用现有 prepare_business_analysis 的 PREPARE_CONTEXT 操作，提交原始问题及原 G3 结构化 intent。一次请求复用原 DISCOVER 和至多一个 EXPLORE 子图，保留真实证据版本，不自动确认实体、核验方向、翻页、创建计划或读取业务数据；旧单步操作继续支持。I8.2.2 默认附加 businessContext：按真实归档边组织领域归属、规格、计算、规则和资源。trace_analysis_evidence BUSINESS_CONTEXT 可对指定历史图的分组分页；跨图桥接仍使用 RELATION_OVERVIEW。没有新的业务关系或数据访问。

所有宿主必须加载 `project/analysis_app/ontology_application.md` 为应用指令（根 AGENTS.md 为入口提示；也可读取 MCP resource `ontology://application-policy`，客户端须支持并主动加载）。单纯注册工具不会自动加载规范。默认业务视图、审核 OFF；不自动搜索任何 Cline 环境或复制凭据。仅 Cline 宿主由运营者事先配置 `ONTOLOGY_REVIEW_BACKEND=cline`，`review_handoff.py --backend cline` 才调用已配置独立审核，禁止智能体自身设置变量或修复信任。DSH/DeerFlow 不使用 Cline 专用规则。

Agent A：理解用户问题 → 召回 G2/G3 本体子图 → 给出业务分析路径 → 需要时创建 G4 计划并按授权调用 G5 → 生成完整初稿及精确证据引用。普通业务回答不默认展示内部 ID/技术状态，只在追问时回溯。无需数值时不访问数据库，不强制创建数值任务。

Agent B：收到 A 已有回答（不是原始问题的单独审查），按 `project/本体/validation_ontology` 中的校验知识审阅；仅针对错误、遗漏及证据边界，最多一次定向补证与终审。不独立取数、计算、授权或修改本体。由 A 修订并交付，最终日志按实际回执保留。

- 现有 Cline 宿主通过 `analysis_app/review_handoff.py` 与独立 Cline CLI profile 实现；配置仍需目标机器自行处理，审核工具/MCP 禁用，独立空工作目录手动信任。这个适配器不属于 MCP 核心的必要依赖。
- 其他宿主可复用 `analysis_app/review_handoff.py` 中的 `Draft`、`Review`、`review_draft(draft, invoke=...)`。`invoke(prompt)` 由宿主实现，使用独立 B 会话，返回符合 Review 的 JSON 对象（不要返回自由文本）；该函数复用已有校验规则、报告验证及有界定点补证。调用模块时把 `project/analysis_app` 加入 Python import path。`review_finalize.py` 按现有协议检查草稿/报告/终稿及处置记录。先用 `--prepare-only` 查看输入契约（`question`、`draft`、可选 `analysisId`/`analysisRevision`、`evidence` 等），无需调用模型。
- 本包**未实现** DeerFlow 的独立 B 调用适配器；需在实际宿主按其任务/智能体能力接入。仅注册 MCP 不会自动开启双智能体审核。不要直接把整个项目或密钥交给 B；只传必要初稿和证据摘要。失败时说明未完成审核，不伪造 PASS，不无限循环。审核回执证明流程与版本一致，不证明整段语义正确。

## 7. 目标验收问题

1. 财富管理业务可以从哪些方面评价？（先知识与子图，不取数；领域、指标和分析方向）
2. 营业收入与利润总额之间存在怎样的关系？（区分统计口径、计算依赖与缺口）
3. 根据本体推导新增客户数需要哪些业务事实，并发现当前 MySQL 可支撑的资源。（有需要时读取元数据，不计算数值）
4. 你上一轮为什么推荐这个指标？（只读取原结论证据，不重新召回或取数）
5. 审核智能体是否发现回答中超出证据的表述？修订后保留审核记录。（目标宿主 B 适配后才可验收）

先完成 1–3，再做跨轮回溯和独立审核。标准 MCP 发布与平台上的全功能业务验收分别记录。

## I8.2.3 — Dynamic directions
`prepare_business_analysis`: prefer `VALIDATE_DIRECTIONS` after `PREPARE_CONTEXT` or focused retrieval. It expands archived graph/edge references into existing G3 claims; no new tools, model calls, permanent relationships or execution privileges. Existing `VALIDATE_PROPOSALS` remains supported. Free-text hypotheses are not verified facts. See `project/analysis_app/ontology_application.md`.
