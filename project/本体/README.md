# I8.1 通用应用规范

现行规范：`analysis_app/ontology_application.md`（项目根目录）；MCP resource `ontology://application-policy` 可按需读取，宿主必须主动加载。默认业务视图与独立审核 OFF。Cline 独立审核只允许运营者显式配置 `ONTOLOGY_REVIEW_BACKEND=cline` 并选 `--backend cline`；其他宿主使用明确的独立适配器，不读取或复制 Cline 配置。以下 I7.3 运行环境说明仍适用，Cline 部分仅用于选择该宿主的部署。

# 当前项目维护入口（I7.3）

本项目只承接分支机构经营评价与智能诊断。业务目录、9类业务实体、计算/规则、校验本体、G2–G5 和双智能体协作均沿用现有实现。I7.2 只明确工程布局，不移动或修改已有业务/runtime文件，不删除兼容功能。

## 正式运行与发布范围

- 唯一整合 MCP 入口：项目根目录下的 `本体/performance_mcp.py`。当前入口代码声明服务版本 3.9.14-i822-business-context、21项工具；I8.2.1 在现有 prepare_business_analysis 中新增 PREPARE_CONTEXT（组合 DISCOVER 与单页 EXPLORE），保留既有 G3 协议；I8.2.2 附加 businessContext，并通过历史工具 BUSINESS_CONTEXT 分组分页；应用层独立审核闭环为 I6.4.3。不要把下方历史版本号或旧迁移脚本当作现行部署依据。
- 根目录运行命令（当前已配置的 Python 环境）：`python -B -X utf8 本体/performance_mcp.py`。Cline 已有环境配置仍需保留；此阶段没有修改其配置或凭据。MySQL 元数据/原始事实与既有评价兼容通道仍是不同能力，不能据此宣称所有旧 TiDB 评价工具已切换为 MySQL。
- `指标/` 是现有业务知识、JSON Schema、数据源及图谱映射定义；`本体/01_模型定义/`、`本体/计算定义/` 保存实体、关系和计算定义；`本体/validation_ontology/` 保存校验知识及服务。不要复制或重写这些权威文件。
- `本体/` 中 Python 模块是 MCP/语义分析/资源及执行实现；`分公司评价/` 仍为现有评分配置、兼容实现和仿真 CSV，启动入口仍导入其模块；旧 TiDB 实现亦保留，不在此阶段删除。
- `analysis_app/` 和 `.clinerules/` 是上层双智能体协作；`g3_evidence.sqlite3` 和 `review_receipts/` 是本地历史状态，不属于基础部署包。需要历史时应单独、明确备份迁移，不能静默复制正在运行的数据库或历史授权。
- `deployment_layout.json` 是本阶段的明确文件分类和发布范围。BASE 是基础部署库存；DEVELOPMENT 为测试和审计资料；RETAIN_ONLY 为原历史迁移文件。未明确列入 BASE 的文件不进入未来基础包。新增业务文件应先归类；已有指标与规则修改不需要更换目录。
- 项目根目录运行 `python -B -X utf8 本体/校验工具/check_project_layout.py` 可检查布局完整性。结果 READY 仅证明文件清单完整，不代表数据库、Cline、模型或跨机运行已验证。I7.3 配置入口见下方；本发布包的独立部署步骤见上级 README_DEPLOYMENT.md。

## I7.3 本地部署配置（现行）

- 不新增第二套本体配置。`deployment_config.py` 仅生成目标机器的 MCP 启动配置片段，并检查本地依赖；不加载密钥、不写 Cline 配置、不打开数据库、不调用模型。已有源码继续按 `__file__` 相对路径加载。
- 在目标项目根目录，使用拟运行 MCP 的 Python 3.13 环境执行 `python -m pip install -r requirements-mcp.txt`，再执行 `python -B -X utf8 deployment_config.py check`。此检查仅限当前终端，非联网或全链路验收。
- 通用客户端使用 `python -B -X utf8 deployment_config.py stdio-entry`；Cline 兼容模式执行 `python -B -X utf8 deployment_config.py cline-entry` 输出 `mcpServers` 下的单个服务条目。将 command、args 和 env 中的非敏感项合并到实际 Cline 设置中的同名服务；不要覆盖旧 env、其他服务或审批配置。MYSQL_PASSWORD 由部署者在 Cline 本地提供，不进入项目、不输出。现有环境无需改变已正确的路径与配置。非默认数据库/用户/端口可用 `--mysql-database`、`--mysql-user`、`--mysql-port`。仅支持现有本地回环 MySQL；旧 TiDB 兼容工具并未因此迁移。
- `G3_EVIDENCE_DB` 默认生成指向目标项目根目录的 `g3_evidence.sqlite3` 的绝对路径；若已有非默认历史库，使用 `--evidence-db` 指定原路径。新部署不复制历史授权或回执；如需历史另行备份迁移。交互授权终端必须显式设为与 MCP 相同的证据库，再在 `本体/` 下用同一 Python 执行 `-m semantic_analysis.plan`。
- Agent A 按 `.clinerules/ontology_response_rules.md` 调用审核模块，使用与 MCP 相同的 Python；Agent B 继续使用目标机器 PATH 上的独立 Cline CLI、用户主目录 `.cline-ontology-review` 和 `.cline-ontology-review-workspace`，后者必须为空且手动信任。目标机器单独配置模型，不复制 provider 密钥；保留隔离、禁用审核工具/MCP、禁止自动信任。检查器不能证明模型配置或信任已生效。
- 新机 MySQL 需另外准备现有八张业务表与只读账号；当前 BASE 不含数据库数据和初始化 SQL。发布包的可选初始化材料位于上级 database_demo/；不得把本阶段检查结果当作业务数值或模型可用性保证。


### I8.2.3
`VALIDATE_DIRECTIONS` 用真实历史子图边引用简化原 G3 断言提交，不修改本体关系或执行授权。正式接口及状态说明见 `analysis_app/ontology_application.md`。
