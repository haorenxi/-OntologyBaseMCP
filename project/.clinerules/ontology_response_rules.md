# Cline 专用薄适配器 I8.1

先读取并遵循 `analysis_app/ontology_application.md`（通用业务规范，唯一权威）。本文件不适用于 DSH/DeerFlow。只有运营者事先在实际审核调用进程环境设置 `ONTOLOGY_REVIEW_BACKEND=cline` 且完成独立 profile 和手动信任时，才可进行下述审核；否则跳过。禁止智能体自行设置该变量、复制配置或密钥、查询其他 profile、修改信任或自动批准。正常完成业务回答，不因未配置审核器而停顿。

## 仅 Cline 宿主、运营者已配置的可选审核适配器
- 只针对实质性业务分析回答，不审核用户问题，不用于工程开发、简单状态或历史回溯。A 按原有 G2/G3/G4/G5 完成分析并写出业务化完整初稿（正常业务答案，不展示内部编号、哈希或流程；必要口径保留）。不得先把初稿作为最终答复发送用户。
- A 创建本轮唯一的 UTF-8 临时 JSON（question、完整 draft、可选 exact analysisId+analysisRevision、evidence=[reference+summary] 最多12项，不含密钥、原始明细或无关历史）。使用当前 MCP 启动配置 command 对应的 Python（先确认终端 python 指向同一解释器；否则使用该解释器绝对路径），在项目根目录执行一次：python -B -X utf8 analysis_app/review_handoff.py --backend cline --input "<本次初稿路径>" --output "<本次新审核报告路径>"。使用文件输出，避免 PowerShell 管道乱码；读取该 JSON 中的实际 review 和所引 targetedKnowledge。不要把用户原话拼接进 shell。终端按既有审批策略，不开启全局自动批准。B 只针对疑点最多4项定向补证并终审一次，不全量召回、不取数、不重新计算。
- PASS：直接使用经过有限审核的完整初稿，不追加新事实。REVISE：逐条判断，基于实际本体证据修正错误及必要缺口；未证明的新增事实不采纳，摘要不足不等于矛盾。已验证正文不删减；不得把草稿状态或工作口径描述成官方批准。若实质性高风险矛盾不能解决，明确保留必要条件/限制，不继续给未经支持的结论。仅按筛选后的意见局部修订，禁止再次调用 B 或重新做全量业务分析。
- 修订后 A 保存本轮最终 JSON（finalAnswer 是将要原样展示给用户的完整正文；decisions 为 findings 顺序从1开始的每条处置：findingIndex、action=APPLIED/REMOVED/QUALIFIED/RETAINED、reason、finalExcerpt=实际最终正文中的精确片段，REMOVED 时为空、evidenceRefs=本次真实引用，可为空）。PASS 则 decisions=[] 且 finalAnswer 与原 draft 完全一致。REVISE 必须逐条一一处置；未采纳意见也写明根据，高严重度矛盾不能无条件保留。执行一次：python -B -X utf8 analysis_app/review_finalize.py --draft "<初稿路径>" --review "<审核报告路径>" --final "<最终JSON路径>"。闭环脚本只比对版本、初稿及最终文本哈希、引用和处置记录，不证明语义正确，不独立再调用模型或提供授权。
- 实质性结论仍按 I4.3 在最终修订后用实际 analysis/plan/execution 引用保存，不复制全部底层证据；review-closure 和 review-knowledge 编号属于应用审核回执，不冒充 G3/G5 fact 或 proposal claim ID。成功闭环回执自动保存在项目 review_receipts 目录，默认不展示；仅在用户追问审核为何修改时，按对话中确切 reviewId 用 review_finalize.py --trace "<reviewId>"；仅有确切 analysisId+revision 时用 --find-analysis "<analysisId>" --revision N 寻找回执，多条则澄清选择，禁止默认全局最新。业务历史回溯仍使用原 I4.3，不重新取数或审核。
- 若 REVIEW_UNAVAILABLE、未配置 CLI、超时或 CLOSURE_UNAVAILABLE，不重试或开启新一轮审核，不伪装已通过或已保存；正常回答仍可依据已有知识提供，说明必要审核/留痕限制。临时初稿、审核报告及最终JSON按本轮明确路径清理（验收或用户要求保留时保留）；不删除其他历史。无需向用户要求填写机器编号或自行运行审核命令，Cline 终端审批若需要仍由用户确认。最终回答以修订后的业务正文为主，默认不输出审核日志、技术状态和编号。用户主动要求审计才展示。
 
