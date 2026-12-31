"""Single integrated MCP entry point: original evaluation plus S4.5 specification calculation."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ontology_mcp import Ontology, SERVICE_VERSION as KNOWLEDGE_VERSION

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "分公司评价"
sys.path.insert(0, str(EVAL))
from engine.data_provider import CSVProvider, TiDBAPIProvider
from engine.scoring import EvaluationError, _decimal, load_json, validate_config
from run_provider import resolve_participation
from run_provider import evaluate_from_provider

from spec_calculation import CalculationContext, CalculationExecutor, CalculationPlanner
from tidb_facts import TiDBFacts, TiDBFactsConfig
from tidb_calculation import execute, SUCCESS
from subgraph import (AnalysisSubgraphService, DomainScope, ExecutionSubgraphService,
                      ExecutionTarget, GraphTraversal, SeedNode, TraversalError)
from semantic_analysis.mcp_service import (EVIDENCE_PATH_ENV, PreparationRequest, TraceRequest,
                                           SemanticAnalysisMCPService)
from semantic_analysis.execution import ExecutionRequest, PlanExecutionService, ExecutionTraceService
from data_discovery_service import discover_for_analysis, DiscoveryRequest, DiscoveryService, connection_status
from resource_binding import ResourceRequest, ResourceBindingService, resource_business_view, build_resource_review, VERSION as RESOURCE_BINDING_VERSION
from mysql_query import MySQLDataReader, ALLOWED_TABLES as MYSQL_DATA_TABLES
from validation_ontology.service import ValidationRequest, ValidationService, VERSION as VALIDATION_VERSION

BASE_VERSION = "3.2.3-config-authority"
PREVIOUS_APP_VERSION = "3.9.13-i821-analysis-entry"
APP_VERSION = "3.9.15-i823-dynamic-directions"
DEMO_DATASET = load_json(EVAL/"config/evaluation_input_bindings.json")["dataset_id"]
DEFAULT_YEAR = load_json(EVAL/"config/evaluation_groups.json")["evaluation_period"]
KNOWLEDGE_TOOLS = (
    "find_indicators", "get_indicator_specifications", "explain_calculation",
    "explain_calculation_technical", "trace_dependencies", "trace_impact")
BASE_APPLICATION_TOOLS = ("get_indicator_value", "evaluate_branch", "diagnose_branch")
BASE_TOOLS = ("get_service_info", *KNOWLEDGE_TOOLS, *BASE_APPLICATION_TOOLS)
APPLICATION_TOOLS = (*BASE_APPLICATION_TOOLS, "calculate_specification")
SUBGRAPH_TOOLS = ("retrieve_analysis_subgraph", "build_execution_subgraph")
SEMANTIC_ANALYSIS_TOOLS = ("prepare_business_analysis", "trace_analysis_evidence")
PLAN_EXECUTION_TOOLS = ("execute_analysis_plan",)
DATA_DISCOVERY_TOOLS = ("discover_data_resources", "locate_bound_resources")
MYSQL_DATA_TOOLS = ("describe_mysql_table", "query_mysql_data")
VALIDATION_TOOLS = ("validate_business_analysis",)
TOOL_NAMES = ("get_service_info", *KNOWLEDGE_TOOLS, *APPLICATION_TOOLS, *SUBGRAPH_TOOLS, *SEMANTIC_ANALYSIS_TOOLS, *PLAN_EXECUTION_TOOLS, *DATA_DISCOVERY_TOOLS, *MYSQL_DATA_TOOLS, *VALIDATION_TOOLS)
MAX_SUBGRAPH_RESPONSE_BYTES = 512 * 1024


# Strict transport contracts; no arbitrary traversal callbacks, SQL, confirmation
# flags or execution options can be supplied by an MCP caller.
class SubgraphInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SeedNodeInput(SubgraphInput):
    entityType: Literal["BusinessDomain", "IndicatorConcept", "IndicatorSpecification", "BusinessRule"]
    entityId: str = Field(min_length=1, max_length=128)


class DomainScopeInput(SubgraphInput):
    primaryDomainIds: list[str] = Field(default_factory=list, max_length=50)
    secondaryDomainIds: list[str] = Field(default_factory=list, max_length=50)
    includeSecondaryMemberships: bool = True
    allowCrossDomain: bool = True


class TraversalLimitsInput(SubgraphInput):
    maxDepth: int = Field(default=3, ge=0, le=GraphTraversal.HARD_MAX_DEPTH)
    maxNodes: int = Field(default=50, ge=1, le=GraphTraversal.HARD_MAX_NODES)
    maxEdges: int = Field(default=100, ge=0, le=GraphTraversal.HARD_MAX_EDGES)


class AnalysisSubgraphRequest(SubgraphInput):
    seedNodes: list[SeedNodeInput] = Field(min_length=1, max_length=100)
    profiles: list[Literal["DISCOVERY", "SEMANTIC", "COMPUTATION", "PROVENANCE"]] = Field(
        default_factory=lambda: ["DISCOVERY", "SEMANTIC"], min_length=1, max_length=4)
    domainScope: DomainScopeInput = Field(default_factory=DomainScopeInput)
    traversalLimits: TraversalLimitsInput = Field(default_factory=TraversalLimitsInput)
    analysisIntent: str = Field(default="DISCOVERY", min_length=1, max_length=256)
    detail: Literal["summary", "full"] = "summary"


class CalculationContextInput(SubgraphInput):
    datasetId: str = Field(min_length=1, max_length=64)
    organizationId: str = Field(min_length=1, max_length=64)
    organizationLevel: str = Field(min_length=1, max_length=32)
    periodType: str = Field(min_length=1, max_length=32)
    periodKey: str = Field(min_length=1, max_length=16)

    @field_validator("datasetId", "organizationId", "organizationLevel", "periodType", "periodKey")
    @classmethod
    def exact_string(cls, value):
        if not value.strip() or value != value.strip():
            raise ValueError("空值或前后空白不允许；不得猜测或自动修复计算上下文")
        return value


class ExecutionTargetInput(SubgraphInput):
    specificationId: str = Field(min_length=1, max_length=128)
    context: CalculationContextInput


class AnalysisPlanReferenceInput(SubgraphInput):
    analysisPlanId: str = Field(min_length=1, max_length=256)
    revision: int = Field(ge=1)


class ExecutionSubgraphRequest(SubgraphInput):
    targets: list[ExecutionTargetInput] = Field(min_length=1, max_length=ExecutionSubgraphService.MAX_TARGETS)
    analysisPlanReference: AnalysisPlanReferenceInput | None = None
    detail: Literal["summary", "full"] = "summary"


def _validated_request(model, request):
    try:
        # Revalidate even existing model objects: direct Python callers may have
        # used model_construct or mutated a nested object after construction.
        value = request.model_dump() if isinstance(request, model) else request
        return model.model_validate(value)
    except ValidationError as error:
        messages = [".".join(map(str, item["loc"])) + ": " + item["msg"]
                    for item in error.errors(include_input=False, include_url=False)]
        raise EvaluationError("子图请求不符合协议: " + "; ".join(messages[:10])) from error


def _subgraph_response(result, detail):
    """Summary reduces repetition, never hides required graph edges or gaps."""
    if detail == "summary":
        if result["subgraphType"] == "ANALYSIS_CANDIDATE":
            # Canonical edge endpoints plus traversal direction reconstruct hops.
            for witness in result["recallEvidence"]:
                witness["path"] = [{"edgeId": hop["edgeId"], "traversalDirection": hop["traversalDirection"]}
                                   for hop in witness["path"]]
            result["pathEncoding"] = "EDGE_ID_AND_TRAVERSAL_DIRECTION"
        else:
            for target in result["targets"]:
                plan = target.pop("plannerOutput", None)
                target["plannerSummary"] = None if plan is None else {
                    "status": plan["status"], "scope": plan["scope"],
                    "stepCount": len(plan["steps"]),
                    "steps": [{"specificationId": step["specification_id"], "kind": step.get("kind"),
                               "method": step["method"], "expressionId": step["expression_id"]}
                              for step in plan["steps"]],
                }
    result["detail"] = detail
    result["sourceEvidencePolicy"] = "REGISTERED_GRAPH_SOURCES_RETAINED"
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False, default=str)
    if len(encoded.encode("utf-8")) > MAX_SUBGRAPH_RESPONSE_BYTES:
        raise EvaluationError("子图响应超过安全传输上限；请减少种子/目标或缩小分析候选子图范围，技术视图可切换 summary。计算依赖不会静默截断。")
    return _calculation_json_safe(result)
def number(value):
    return format(_decimal(value, "结果数值"), "f")


def provider_mode():
    return os.environ.get("BRANCH_DATA_PROVIDER", "tidb").lower()


def provider_configured():
    mode = provider_mode()
    if mode == "csv":
        return (EVAL / "模拟经营数据.csv").is_file()
    return mode == "tidb" and all(os.environ.get(k, "").strip() for k in (
        "TIDB_API_URL", "TIDB_PUBLIC_KEY", "TIDB_PRIVATE_KEY"))


def create_provider():
    mode = provider_mode()
    if mode == "csv":
        return CSVProvider(EVAL / "模拟经营数据.csv", DEMO_DATASET)
    if mode != "tidb":
        raise EvaluationError("BRANCH_DATA_PROVIDER 必须为 tidb 或 csv")
    keys = [os.environ.get(k, "").strip() for k in (
        "TIDB_API_URL", "TIDB_PUBLIC_KEY", "TIDB_PRIVATE_KEY")]
    if not all(keys):
        raise EvaluationError("TiDB 只读 API 环境变量未配置；不自动回退 CSV")
    return TiDBAPIProvider(*keys)


class DeferredFacts:
    """Do not initialize API credentials or read any facts before the executor requests a leaf."""
    source_name = TiDBFacts.source_name

    def __init__(self, factory):
        self._factory = factory
        self._inner = None
        self._error = None

    def _provider(self):
        if self._error is not None:
            raise EvaluationError(self._error)
        if self._inner is None:
            try:
                self._inner = self._factory()
            except EvaluationError as e:
                self._error = str(e)
                raise
        return self._inner

    @property
    def diagnostics(self):
        if self._inner is not None:
            return self._inner.diagnostics
        return (("configuration", self._error),) if self._error is not None else ()

    def evidence(self):
        return self._inner.evidence() if self._inner is not None else {}

    def specification(self, sid, ctx):
        return self._provider().specification(sid, ctx)

    def data_input(self, sid, eid, node, did, ctx):
        return self._provider().data_input(sid, eid, node, did, ctx)


def _calculation_json_safe(data):
    def convert(v):
        if isinstance(v, Decimal):
            return format(v, "f")
        raise TypeError("Unsupported calculation response value")
    return json.loads(json.dumps(data, ensure_ascii=False, default=convert))


class PerformanceService:
    def __init__(self, ontology=None, provider_factory=None, discovery_service=None):
        self.ontology = ontology if ontology is not None else Ontology()
        self.provider_factory = provider_factory or create_provider
        self.groups = load_json(EVAL / "config/evaluation_groups.json")
        self.scoring = load_json(EVAL/"config/scoring_rules.json")
        validate_config(self.groups,self.scoring)
        self.connection_verified=False
        self._semantic_analysis_service = None
        self._data_discovery_service = discovery_service if discovery_service is not None else DiscoveryService()
        self._mysql_data_reader = None
        self._validation_service = None
        self.items = {i["indicator_id"]: i for g in self.groups["groups"]
                      for i in g["indicators"]}

    def get_service_info(self) -> dict:
        """确认组合服务版本、知识规模、工具清单和仿真数据接入配置；不发起网络请求。"""
        result = self.ontology.get_service_info()
        result.update(applicationPolicyVersion="I8.2.3-1.0", directionProtocolVersion="I8.2.3-1.0", preferredDirectionAction="VALIDATE_DIRECTIONS", businessContextProtocolVersion="I8.2.2-1.0", analysisEntryProtocolVersion="I8.2.1-1.0", preferredBusinessAnalysisAction="PREPARE_CONTEXT", applicationPolicyPath="analysis_app/ontology_application.md", defaultAnswerView="BUSINESS", reviewerDefault="OFF", applicationPolicyResource="ontology://application-policy")
        result.update(validationProtocolVersion=VALIDATION_VERSION, validationTools=list(VALIDATION_TOOLS), validationReadOnly=True, validationFreeTextSupported=False, validationModelInvocationSupported=False)
        result.update(
            serviceVersion=APP_VERSION, knowledgeServiceVersion=KNOWLEDGE_VERSION,
            tools=list(TOOL_NAMES), databaseExecutionSupported=False,
            dataApiQuerySupported=True, evaluationSimulationSupported=True,
            configuredDataProvider=provider_mode(), dataProviderConfigured=provider_configured(),
            dataConnectionVerified=self.connection_verified, dataScope="SIMULATION_ONLY",
            dataConnectionVerificationScope="此进程最近一次已开始数据访问的应用调用成功读取TiDB；非实时健康检查",
            supportedEvaluationYear=self.groups["evaluation_period"],
            supportedDatasetId=DEMO_DATASET,
            dataExecutionNote="知识工具不执行文档SQL；应用工具通过预定义只读API或显式CSV读取仿真数据。",
        )
        try:
            TiDBFactsConfig.from_env()
            configured = True
        except EvaluationError:
            configured = False
        result.update(baseApplicationVersion=BASE_VERSION,
                      specificationCalculationSupported=True,
                      specificationFactApiConfigured=configured,
                      specificationCalculationScope="SIMULATION_ONLY",
                      specificationFactApiNote="配置验证非连接健康检查；仅预定义只读事实API，不执行任意SQL或业务规则。原年度评价连接状态独立。")
        result.update(previousApplicationVersion=PREVIOUS_APP_VERSION,
                      subgraphProtocolVersion="G2-1.0", subgraphTools=list(SUBGRAPH_TOOLS),
                      analysisSubgraphSupported=True, executionSubgraphSupported=True,
                      subgraphReadOnly=True, subgraphExecutionAuthorizationSupported=False,
                      subgraphOutputDetails=["summary", "full"],
                      subgraphMaxResponseBytes=MAX_SUBGRAPH_RESPONSE_BYTES,
                      subgraphNote="只检索本体及调用计算规划器；不查询事实、不执行公式/业务规则/文档SQL，不授权执行。")
        result.update(semanticAnalysisProtocolVersion="G3-1.1", openSemanticProtocolVersion="I5-1.0", openSemanticCuesSupported=True, crossDomainEvidenceOverviewSupported=True, conclusionEvidenceProtocolVersion="I4.3-1.0", conclusionEvidenceSupported=True, conclusionOnDemandTraceSupported=True, semanticAnalysisTools=list(SEMANTIC_ANALYSIS_TOOLS),
                      semanticEvidenceStoreConfigured=bool(os.environ.get(EVIDENCE_PATH_ENV, '').strip()),
                      semanticEvidenceStoreEnvironmentVariable=EVIDENCE_PATH_ENV,
                      semanticAnalysisExecutionAuthorized=False,
                      semanticAnalysisNote="优先轻量EXPLORE，明确范围再FOCUSED；历史证据默认summary，按需full。证据库须显式配置。G3不调用事实API、不授权执行。")
        result.update(analysisPlanProtocolVersion="G4-I4.2", analysisPlanMarketLeafScopeSupported=True, analysisPlanComparableRecipeCheckSupported=True, analysisPlanMySQLFactRecipesSupported=True, analysisPlanIndependentReadinessSupported=True, analysisPlanFactPresenceProbeSupported=True, analysisKnowledgeBasis="REGISTERED_PROJECT_KNOWLEDGE", analysisPlanKnowledgeTasksSupported=True, analysisPlanResourceEvidenceSupported=True, analysisPlanSupported=True,
                      planAuthorizationChannel="LOCAL_INTERACTIVE_OPERATOR_ONLY", planExecutionSupported=True,
                      planNote="G4创建、修订、校验、回溯；正式确认及授权仅本地终端。G5执行独立入口按已保存计划授权及当前知识复核；旧工具独立使用，不属于计划执行证据。")
        result.update(planExecutionProtocolVersion="G5-I4.2", mysqlRunConsistentSnapshotSupported=True, executionTraceProtocolVersion="G5-1.0",
                      planExecutionTools=list(PLAN_EXECUTION_TOOLS), planExecutionScope="SIMULATION_ONLY",
                      planExecutionAuthorizationRequired=True, planExecutionEvidenceStoreConfigured=bool(os.environ.get(EVIDENCE_PATH_ENV, '').strip()),
                      planExecutionEvidenceReadOnlyTrace=True, planExecutionBusinessRulesSupported=False,
                      planExecutionNote="只接受已存计划ID、版本、任务ID及可选显式重跑引用；检查本地授权、知识一致性与持久化证据。配置不等于授权、连接或事实已验证。")
        source_status=connection_status()
        source_type=source_status.get("sourceType","UNKNOWN")
        result.update(dataResourceDiscoverySupported=True, dataResourceDiscoveryProtocolVersion="I2-1.0",
                      dataResourceDiscoveryTools=["discover_data_resources"],
                      dataResourceDiscoveryConfigured=source_status["configured"],
                      dataResourceDiscoverySourceType=source_type,
                      dataResourceSchemaConnectionVerified=bool(source_status["configured"] and self._data_discovery_service.last_verified
                          and self._data_discovery_service.last_source_type==source_type),
                      dataResourceSchemaVerificationScope="当前配置数据源的最近一次本进程discover_data_resources调用；非实时健康检查。资源定位状态见该工具返回。",
                      dataResourceDiscoveryBusinessRowsSupported=False,
                      dataResourceDiscoveryEvidenceIntegrationSupported=True, dataResourceDiscoveryEvidencePersisted=False, dataResourceDiscoveryOptionalEvidenceRetention=True,
                      resourceBindingProtocolVersion=RESOURCE_BINDING_VERSION,
                      resourceBindingTool="locate_bound_resources", resourceBindingG3TargetEvidenceSupported=True,
                      resourceBindingCandidateOnly=True, resourceBindingAuthority="指标/数据源映射/data_source_bindings.json",
                      resourceBindingGraphMapped=True, resourceBindingDirectSpecificationSupported=True,
                      resourceBindingDefaultView="BUSINESS", resourceBindingTechnicalViewSupported=True,
                      resourceBindingReviewSupported=True, resourceBindingReviewLocalRecordOnly=True, resourceBindingBusinessRowAccessSupported=False,
                      resourceBindingEvidencePersisted=False,
                      rawBusinessFactExecutionSupported=False,
                      dataResourceDiscoveryNote="默认本地MySQL，只读Schema发现；显式选择TIDB_HTTPS才使用旧接口。不读取业务记录、不授权执行、无自动回退；G5旧事实API独立，不能执行新业务表的指标。")
        result.update(mysqlDataQuerySupported=True,
                      mysqlDataQueryTools=list(MYSQL_DATA_TOOLS),
                      mysqlDataQueryScope="SIMULATION_ONLY",
                      mysqlDataQueryReadOnly=True,
                      mysqlDataQueryAllowedTables=list(MYSQL_DATA_TABLES),
                      mysqlDataQueryMaxRows=200,
                      mysqlDataQueryNote="只读查询本地MySQL白名单仿真表，用于结合本体口径回答数据问题；不写数据、不执行G5计划、不改变候选映射确认状态。")
        return result

    def locate_bound_resources(self, request: ResourceRequest, view: Literal["BUSINESS","TECHNICAL","REVIEW"] = "BUSINESS", organization_level: Literal["BRANCH","BUSINESS_DEPARTMENT"] | None = None) -> dict:
        """按真实本体ID/已核验G3目标定位候选资源，实时只读Schema校验。
        默认 BUSINESS：候选、关系路径、口径缺口、校验状态与完整分类计数；领域级清单可摘要。
        仅用户明确要求完整字段/关系/文件位置级证据审计时用 TECHNICAL。REVIEW 按一个精确规格及明确 organization_level 生成口径审核清单和阻塞原因，不写审核记录。
        已知统计规格可直接调用本工具；用 explain_calculation(overview) 一次补充规则与文档取数定义，
        不必再重复 data_access 查询。文档SQL可已登记但未展示/未连接。
        候选不等于确认，不读业务行、不执行、不修改证据或授权。
        """
        if view not in ("BUSINESS","TECHNICAL","REVIEW"):
            raise ValueError("未知视图")
        locator=ResourceBindingService(Ontology(),
            schema_loader=self._data_discovery_service.schema_loader,
            record_loader=lambda aid,rev: self._semantic_service()._store().load(aid,rev))
        if view=="REVIEW":
            q=ResourceRequest.model_validate(request.model_dump() if isinstance(request,ResourceRequest) else request)
            if q.analysisRef or len(q.entityRefs)!=1 or q.entityRefs[0].entityType!="IndicatorSpecification":
                return {"status":"EXACT_SPECIFICATION_REQUIRED","executionAuthorized":False,"businessRowsAccessed":False}
            return build_resource_review(locator,q.entityRefs[0].entityId,organization_level)
        if organization_level is not None:raise ValueError("organization_level 仅用于 REVIEW")
        result=locator.locate(request)
        if view=="TECHNICAL":
            return {**result,"view":"TECHNICAL"}
        return resource_business_view(result)

    def discover_data_resources(self, request: DiscoveryRequest | None = None) -> dict:
        """只读数据资源发现：不传request时读取Schema摘要；有requirement时返回候选表和字段；I2分析模式传真实analysisRef及已支持的specificationIds，自动推导当前本体事实需求，各事实独立发现候选。factTermHints仅作为待核验术语，不得添加未知事实。retainEvidence=true 时把I2候选快照保存在现有证据库并返回resourceEvidenceId；默认不保存。禁止任意SQL、业务数据读取及执行授权；候选不等于已确认来源。"""
        if request is not None:
            try:
                request=DiscoveryRequest.model_validate(request.model_dump() if isinstance(request,DiscoveryRequest) else request)
            except (ValueError,TypeError):
                return {"status":"INVALID_REQUIREMENT","executionAuthorized":False,"businessRowsAccessed":False}
            if request.analysisRef:
                try: store=self._semantic_service()._store()
                except ValueError: return {"status":"ANALYSIS_TARGET_EVIDENCE_UNAVAILABLE","executionAuthorized":False,"businessRowsAccessed":False}
                return discover_for_analysis(self._data_discovery_service,request,self.ontology,store)
        return self._data_discovery_service.discover_data_resources(request)

    def _mysql_reader(self):
        if self._mysql_data_reader is None:
            self._mysql_data_reader = MySQLDataReader()
        return self._mysql_data_reader

    def describe_mysql_table(self, table_name: str) -> dict:
        """只读返回本地MySQL仿真表的字段结构与本体候选语义注解（业务含义、字段角色、约束）。仅在需要核验实际机构身份/资源或数据时核对字段；纯知识框架无需访问数据库；不读取业务行、不授权执行。"""
        return self._mysql_reader().describe_table(table_name)

    def query_mysql_data(self, sql: str, max_rows: int = 50) -> dict:
        """只读查询本地MySQL仿真表并返回实际数据行（columns/rows），用于明确的只读事实问题；例如实际机构身份先核对 sim_branch_directory 字段后定向查询，不必先查指标。普通分析框架不调用。本工具不替代受控指标计算。指标相关事实问题调用顺序：先用知识工具确认口径（find_indicators→get_indicator_specifications→explain_calculation），再用 describe_mysql_table 或 discover_data_resources 核对字段，最后才查询数据；回答时说明口径、数据范围（SIMULATION_ONLY、候选映射未确认）并列出所用表。sql 仅允许单条 SELECT/WITH 查询，只能引用白名单 sim_* 表，禁止写操作、跨库和系统表；结果在只读事务中返回，默认最多50行、上限200行。本工具不经过TiDB、G4/G5计划或证据链。"""
        return self._mysql_reader().query(sql, max_rows)

    def _semantic_service(self):
        if self._semantic_analysis_service is None:
            self._semantic_analysis_service = SemanticAnalysisMCPService(self.ontology, AnalysisSubgraphRequest)
        return self._semantic_analysis_service

    def prepare_business_analysis(self, request: PreparationRequest) -> dict:
        """开放式经营评价、分析方向与跨域业务问题的首选入口；简单定义不强制走G3。业务回答默认中文业务名称、关键依据和限制，不展示内部ID；只有需要实际数据才进入资源与数值计划。G3首选 PREPARE_CONTEXT(intent)：一次提交原问题及结构化意图，复用DISCOVER与单页EXPLORE，保存真实版本并返回businessContext（真实关系分组及证据引用）；歧义保留候选，不自动选定或扩大范围。需继续使用返回analysisId和revision作为expectedRevision。DISCOVER意图仍兼容；CATALOG_PAGE按需；RETRIEVE默认EXPLORE，遇STOP_AND_CLARIFY_SCOPE先澄清，FOCUSED定向召回；VALIDATE_PROPOSALS核验方向。G4: PLAN_CREATE引用实际analysisId/analysisRevision及proposalId创建计划；PLAN_REVISE增量版本；PLAN_VALIDATE复用G2，仅校验，不查询事实；I3支持knowledgeTasks与resourceEvidenceIds，资源附件默认只校验版本且不授予执行权限。I3.1 knowledgeAnalysisStatus与factValidationStatus独立，analysisMode=KNOWLEDGE_ANALYSIS禁止数值任务；checkFactPresence=true时仅对当前MySQL候选字段做非空存在性只读核验，不返回业务值、不等同口径确认。I4.1 数值任务可传 factRecipes：按G2事实ID、当前I2证据、表、度量、聚合、日期、机构及过滤条件提供本次分析假设，校验后走原G5；不修改本体永久映射。仅年度分公司、datasetId为当前物理库名。I4.2 同一计划可包含多个经G3支持的规格及独立事实定义，市场叶事实显式marketValues指定市场编码，不按机构过滤；同一指标跨年比较需保持事实读取口径一致。I5 SEMANTIC_CUES按真实本体名称、定义、归属理由搜索模型拆解短语，结果只用于已有MatchSuggestion；跨领域方向CROSS_DOMAIN_EXPLORATION须有真实共享归属，不是计算关系。I4.3 CONCLUSION_RECORD关联历史G3/可选G4及已执行G5，claims区分KNOWLEDGE、MEASURED（服务端取已存结果）、INTERPRETATION、HYPOTHESIS、LIMITATION，不自动证明模型文字或因果。模型报告的用户范围不是正式确认；MCP不提供授权动作。"""
        return self._semantic_service().prepare_business_analysis(request)

    def trace_analysis_evidence(self, request: TraceRequest) -> dict:
        """G3历史证据回溯：RECORD、HISTORY、GRAPH_PAGE、OBJECT。G4 PLAN_TRACE使用analysisPlanId、revision读取计划、历史、事件、执行子图；默认summary。G5 EXECUTION_TRACE以真实executionId按需回溯，history按analysisPlanId及明确revision查询。I8.2.2 BUSINESS_CONTEXT按指定analysisId/revision/graphId投影归档子图，group可分页；不重新召回。I5 RELATION_OVERVIEW按实际analysisId/revision读取已归档子图，分页展示domains/bridges/relations及原始边证据，不重新召回。I4.3 CONCLUSION_FIND按明确analysisId或原问题字面片段查历史结论（多结果需澄清），CONCLUSION_TRACE使用已保存conclusionId，按summary/decision/semantic/calculation/data/conclusion分节回溯；默认业务问题不展示底层证据。只读，不重新召回、取数或计算。"""
        return self._semantic_service().trace_analysis_evidence(request)

    def validate_business_analysis(self, request: ValidationRequest) -> dict:
        """I6.3.2 read-only quality knowledge and atomic checks. CATALOG lists the ontology;
        GET_RULES takes targetTypeId and optional signals; CHECK takes targetTypeId and structured
        claims. Use VT05 for mixed conclusion assertions. Checks current registered entity/property/
        relation, scope mismatch, causal evidence limitations, exact archived conclusion references
        and measured results. PASS applies only to the asserted comparison, never to free text or
        full business correctness. No model invocation, SQL, execution, or archive writes."""
        if self._validation_service is None:
            self._validation_service = ValidationService(self.ontology)
        return self._validation_service.run(request)

    def execute_analysis_plan(self, request: ExecutionRequest) -> dict:
        """G5受控执行：只接受已保存analysisPlanId、expectedRevision和已授权taskIds；repeatOf仅显式刷新。须有本地终端仿真授权，不接受聊天授权或业务参数；I4.2 对已校验factRecipes使用同一个MySQL一致性只读事务完成多指标事实聚合、登记证据并复用本体计算，不回退TiDB；不执行文档SQL、评分或业务规则。重复请求返回原执行，不自动重试。回溯用EXECUTION_TRACE。"""
        req = _validated_request(ExecutionRequest, request)
        store = self._semantic_service()._store()
        # Re-read registered ontology from the project before checking the
        # pinned G4 knowledge digests. Never trust a startup-only cached graph.
        runner = PlanExecutionService(Ontology(), store, self._make_facts)
        result = runner.execute(req)
        # Even a reused historical execution must pass G5.5 association checks
        # before terminal values are exposed through this MCP entry.
        checked = ExecutionTraceService(store).trace({
            "action": "EXECUTION_TRACE", "executionId": result["executionId"]})
        evidence_status = checked["evidenceStatus"]
        if evidence_status in ("INCONSISTENT", "NOT_CAPTURED"):
            return {"executionId": result["executionId"], "analysisPlanId": result["analysisPlanId"],
                    "revision": result["revision"], "status": "RESULT_WITHHELD",
                    "executionEvidenceStatus": evidence_status, "scope": "SIMULATION_ONLY",
                    "notice": "执行证据无法完整核验；不返回结果值，不自动重跑。请检查历史证据。"}
        # A concurrent in-flight run may append evidence between the runner's
        # summary and the trace read. Do not mix observations from two heads.
        if checked["eventCount"] != result["eventCount"]:
            return {"executionId": result["executionId"], "analysisPlanId": result["analysisPlanId"],
                    "revision": result["revision"], "status": "RESULT_CHANGED_DURING_TRACE",
                    "scope": "SIMULATION_ONLY",
                    "notice": "执行记录在读取期间发生变化；请只读回溯该executionId，不重跑。"}
        return _calculation_json_safe({**result, "executionEvidenceStatus": evidence_status,
            "historicalAuthorizationVerified": checked["historicalAuthorizationVerified"],
            "conclusionEvidenceStatus": "NOT_CAPTURED_IN_G5",
            "notice": "仅仿真；原始单位未作业务确认。仅有终态且证据已核验的成功任务可用于结果解释；相关性不代表因果。执行回溯不重新取数。"})

    def _check_request(self, branch_id, evaluation_year, dataset_id):
        if not isinstance(branch_id, str) or not branch_id.strip() or branch_id != branch_id.strip() or len(branch_id) > 32:
            raise EvaluationError("请提供有效机构ID")
        if dataset_id != DEMO_DATASET or evaluation_year != self.groups["evaluation_period"]:
            raise EvaluationError("当前数据集或年度与评价配置不匹配，不能跨期间或数据集")

    def _spec_for_item(self, item_id):
        if item_id in self.groups.get("evaluation_derived_items", {}):
            return None, "EVALUATION_DERIVED_ITEM"
        specs = self.ontology.get_indicator_specifications(item_id)
        compatible = [s for s in specs
                      if s["specificationType"] == "ASSESSMENT"
                      and s["timeGranularity"] == "ANNUAL"
                      and s["periodType"] not in ("UNCONFIRMED", None, "")
                      and s["businessScenario"] == "分支机构年度经营绩效考核"
                      and "BRANCH" in s["organizationScope"]["levels"]]
        if len(compatible) != 1:
            return None, "NO_UNIQUE_ASSESSMENT_SPEC"
        return compatible[0]["specificationId"], "DEMO_STRUCTURAL_MATCH"

    def get_indicator_value(self, specification_id: str, branch_id: str,
                            evaluation_year: int = DEFAULT_YEAR,
                            dataset_id: str = DEMO_DATASET) -> dict:
        """查询指定年度考核规格的仿真实际值和目标值。仅支持本评价数据集；不支持月度/YTD/真实值，不推测缺失规格。"""
        self._check_request(branch_id, evaluation_year, dataset_id)
        spec = self.ontology.entities["IndicatorSpecification"].get(specification_id)
        if not spec:
            raise EvaluationError("未知指标规格")
        iid = spec["indicatorId"]
        if iid not in self.items:
            raise EvaluationError("该规格未纳入当前仿真评价输入")
        matched, status = self._spec_for_item(iid)
        if matched != specification_id:
            raise EvaluationError("规格与当前年度考核数据不兼容；禁止跨口径映射")
        self.connection_verified=False
        provider = self.provider_factory()
        rows = provider.get_branch_inputs(dataset_id, evaluation_year, branch_id)
        if any(r.dataset_id != dataset_id or r.branch_id != branch_id
               or r.evaluation_year != evaluation_year for r in rows):
            raise EvaluationError("数据集、机构或期间不匹配")
        matches = [r for r in rows if r.item_id == iid]
        if len(matches) != 1:
            raise EvaluationError("该评价输入不存在或重复")
        r = matches[0]
        if not r.branch_name:
            raise EvaluationError("机构名称缺失")
        decisions=self._participation()
        response = {
            "dataStatus": "SIMULATED", "source": provider.source_name,
            "datasetId": dataset_id, "evaluationYear": evaluation_year,
            "branchId": branch_id, "branchName": r.branch_name,
            "indicatorId": iid, "indicatorName": self.items[iid]["indicator_name"],
            "specificationId": specification_id, "mappingStatus": status,
            "actualValue": number(r.actual), "targetValue": number(r.target),
            "participation": "EXCLUDED_IN_SIMULATION" if iid in decisions else "SIMULATION_INPUT",
            "participationDecision": decisions.get(iid),
            "notice": "仿真评价输入的结构映射，非正式规格取数绑定；单位未确认。未执行本体文档SQL。",
        }

        self.connection_verified=provider.source_name=="TIDB_DATA_SERVICE"
        return response

    def _participation(self):
        rules=load_json(ROOT/"指标/指标业务语义与规则/business_rules.json")
        return resolve_participation(self.groups,rules,self.groups["evaluation_period"])

    def _evaluate_many(self, branch_ids, evaluation_year, dataset_id, simulate_pending):
        self.connection_verified=False
        if simulate_pending is not True:
            raise EvaluationError("必须由用户明确允许仿真及待确认规则后才能执行")
        for bid in branch_ids:
            self._check_request(bid,evaluation_year,dataset_id)
        provider=self.provider_factory()
        result=evaluate_from_provider(provider,dataset_id,evaluation_year,branch_ids,
            simulate_pending=True,groups=self.groups,scoring=self.scoring)
        self.connection_verified=provider.source_name=="TIDB_DATA_SERVICE"
        return result["branch_results"],provider.source_name

    def _evaluate(self, branch_id, evaluation_year, dataset_id, simulate_pending):
        results,source=self._evaluate_many([branch_id],evaluation_year,dataset_id,simulate_pending)
        return results[0],source

    def _summary(self, result, source, dataset_id):
        ev=result["score_evidence"]
        breakdown=ev["breakdown"]
        trace=result["trace_summary"]
        active=[r for r in result["indicator_results"] if r["participates"]]
        unmapped=[r["indicator_id"] for r in active
            if self._spec_for_item(r["indicator_id"])[1]=="NO_UNIQUE_ASSESSMENT_SPEC"]
        pending_derived=[{"itemId":d["item_id"],"readiness":d["readiness"]}
            for d in trace.get("derived_calculations",[]) if d.get("readiness")]
        return {
            "dataStatus":"SIMULATED","source":source,"datasetId":dataset_id,
            "branchId":result["branch_id"],"branchName":result["branch_name"],
            "evaluationYear":result["evaluation_period"],
            "scope":"专项经营绩效评价（非全部考核）","specializedScore":number(result["specialized_evaluation_score"]),
            "conversionFactor":number(result["conversion_factor"]),"finalScore":number(result["final_score"]),
            "maxFinalScore":number(breakdown["max_final_score"]),
            "scorePolicy":{k:number(v) for k,v in ev["policy"].items() if k in ("minimum","maximum","target_score","factor")},
            "displayDecimalPlaces":ev["policy"]["display_decimal_places"],
            "scoreBreakdown":{k:number(v) for k,v in {
                "baselineFinalScore":breakdown["baseline_final_score"],
                "totalWeightedShortfall":breakdown["total_weighted_shortfall"],
                "totalWeightedSurplus":breakdown["total_weighted_surplus"],
                "finalScore":breakdown["final_score"],"maxFinalScore":breakdown["max_final_score"],
                "reconciliationResidual":breakdown["reconciliation_residual"]}.items()},
            "calculationBasis":ev["calculation_basis"],
            "participatingCount":len(active),
            "excludedItems":[r["indicator_id"] for r in result["indicator_results"] if not r["participates"]],
            "participationDecisions":trace.get("participation_decisions",{}),
            "limitations":{"simulationOnly":True,"unitStatus":"UNCONFIRMED",
                "formalSpecificationBindingConfirmed":False,"unmappedAssessmentItems":unmapped,
                "derivedInputReadiness":pending_derived},
        }

    def _indicator(self, row, group, result):
        iid=row["indicator_id"]
        specification_id,status=self._spec_for_item(iid)
        ev=result["score_evidence"]["items"][iid]
        output={
            "indicatorId":iid,"indicatorName":row["indicator_name"],
            "specificationId":specification_id,"mappingStatus":status,
            "groupName":group["group_name"],"actualValue":number(row["actual_value"]),
            "targetValue":number(row["target_value"]),"completionRate":number(row["completion_rate"]),
            "indicatorScore":number(row["indicator_score"]),"effectiveWeight":number(ev["effective_weight"]),
            "finalContribution":number(ev["final_contribution"]),
            "shortfallTo100":number(ev["shortfall"]), # legacy alias for target score=100 only (see below)
            "weightedShortfall":number(ev["shortfall"]),"weightedSurplus":number(ev["surplus"]),
            "shortfallShare":None if ev["shortfall_share"] is None else number(ev["shortfall_share"]),
            "scoreCapApplied":row["score_cap_applied"],"floorApplied":row["floor_applied"],
            "calculationFormula":row["calculation_formula"],
        }
        if result["score_evidence"]["policy"]["target_score"]!=Decimal(100):
            output.pop("shortfallTo100")
        for derived in result["trace_summary"].get("derived_calculations",[]):
            if derived["item_id"]==iid:
                output["derivedCalculation"]=derived
        return output

    @staticmethod
    def _json_safe(result):
        import json
        return json.loads(json.dumps(result,ensure_ascii=False,default=number))

    def evaluate_branch(self, branch_id: str = "", evaluation_year: int = DEFAULT_YEAR,
                        dataset_id: str = DEMO_DATASET,
                        simulate_pending: bool = False,
                        detail: Literal["summary", "full"] = "summary",
                        branch_ids: list[str] | None = None) -> dict:
        """用户明确允许仿真后，调用现有 B1 评价引擎；branch_id 单机构或 branch_ids 多机构（二选一）。批量默认仅总分；单机构默认总分与组得分。full 返回参与项目明细。"""
        if detail not in ("summary", "full"):
            raise EvaluationError("detail 必须为 summary 或 full")
        if simulate_pending is not True:
            raise EvaluationError("必须由用户明确允许仿真及待确认规则后才能执行；simulate_pending=true")
        if branch_ids is not None:
            if branch_id or not isinstance(branch_ids, list) or not 1 <= len(branch_ids) <= 20:
                raise EvaluationError("branch_id 与 branch_ids 二选一；批量1至20家机构")
            for bid in branch_ids:
                self._check_request(bid, evaluation_year, dataset_id)
            if len(set(branch_ids)) != len(branch_ids):
                raise EvaluationError("机构ID不得重复")
            results,source=self._evaluate_many(branch_ids,evaluation_year,dataset_id,simulate_pending)
            return {
                "dataStatus": "SIMULATED", "source": source,
                "datasetId": dataset_id, "evaluationYear": evaluation_year,
                "scope": "专项经营绩效评价（非全部考核）",
                "branchResults": [self._render_evaluation(r, source, dataset_id, detail,
                                                         include_groups=(detail == "full"))
                                  for r in results],
            }
        r, source = self._evaluate(branch_id, evaluation_year, dataset_id, simulate_pending)
        return self._render_evaluation(r, source, dataset_id, detail)

    def _render_evaluation(self, r, source, dataset_id, detail, include_groups=True):
        result = self._summary(r, source, dataset_id)
        if include_groups:
            result["groups"] = [
                {"groupId": g["group_id"], "groupName": g["group_name"],
                 "groupWeight": number(g["group_weight"]), "groupScore": number(g["group_score"]),
                 "weightedContribution": number(g["weighted_contribution"]),
                 "finalContribution": number(r["score_evidence"]["group_final_contributions"][g["group_id"]])}
                for g in r["group_results"]]
        if detail == "full":
            result["indicators"] = [self._indicator(row, g, r)
                                    for g in r["group_results"] for row in g["indicators"]]
            result["derivedCalculations"] = r["trace_summary"].get("derived_calculations", [])
        return self._json_safe(result)

    def diagnose_branch(self, branch_id: str, evaluation_year: int = DEFAULT_YEAR,
                        dataset_id: str = DEMO_DATASET,
                        simulate_pending: bool = False, top_n: int = 5) -> dict:
        """用户明确允许仿真后，按实际得分相对配置目标基准的折算加权缺口排序；不推断业务根因。"""
        if isinstance(top_n, bool) or not isinstance(top_n, int) or not 1 <= top_n <= len(self.items):
            raise EvaluationError("top_n 必须为正整数且不超过评价项目数量")
        r, source = self._evaluate(branch_id, evaluation_year, dataset_id, simulate_pending)
        result = self._summary(r, source, dataset_id)
        weak = [self._indicator(row, g, r)
                for g in r["group_results"] for row in g["indicators"]
                if r["score_evidence"]["items"][row["indicator_id"]]["shortfall"] > 0]
        weak.sort(key=lambda i: (-Decimal(i["weightedShortfall"]), i["indicatorId"]))
        selected=weak[:top_n]
        total=r["score_evidence"]["breakdown"]["total_weighted_shortfall"]
        displayed=sum((Decimal(i["weightedShortfall"]) for i in selected),Decimal(0))
        result.update(
            diagnosisMethod="按距配置目标基准的正向折算加权缺口排序；不是业务因果归因",
            weakIndicatorCount=len(weak), weakIndicators=selected,
            coverage={"totalWeakIndicatorCount":len(weak),"displayedWeakIndicatorCount":len(selected),
                      "omittedWeakIndicatorCount":len(weak)-len(selected),"totalWeightedShortfall":number(total),
                      "displayedWeightedShortfall":number(displayed),"omittedWeightedShortfall":number(total-displayed)},
            rootCauseStatus="INSUFFICIENT_DATA",
            rootCauseNote="仅有年度评价输入，无法解释真实经营原因。不能将考核规格替换为月度或累计收入规格；缺少下游实际值。",
        )
        return self._json_safe(result)


    def _make_executor(self):
        return CalculationExecutor(CalculationPlanner(self.ontology))

    def _make_facts(self, context):
        return TiDBFacts(TiDBFactsConfig.from_env(), context)

    def retrieve_analysis_subgraph(self, request: AnalysisSubgraphRequest) -> dict:
        """只读业务候选子图：传入 request.seedNodes（已有精确ID）、profiles、domainScope 和 traversalLimits。默认 summary 保留节点、关系、召回路径和原始来源；full 提供完整路径字段。不要自行推断关系、因果或事实数据。"""
        req = _validated_request(AnalysisSubgraphRequest, request)
        try:
            if getattr(self, "_analysis_subgraph_service", None) is None:
                self._analysis_subgraph_service = AnalysisSubgraphService(self.ontology)
            scope = req.domainScope
            limits = req.traversalLimits
            result = self._analysis_subgraph_service.retrieve_analysis_subgraph(
                [SeedNode(s.entityType, s.entityId) for s in req.seedNodes],
                profiles=req.profiles, domain_scope=DomainScope(tuple(scope.primaryDomainIds),
                    tuple(scope.secondaryDomainIds), scope.includeSecondaryMemberships, scope.allowCrossDomain),
                analysis_intent=req.analysisIntent, max_depth=limits.maxDepth,
                max_nodes=limits.maxNodes, max_edges=limits.maxEdges)
        except TraversalError as error:
            raise EvaluationError(str(error)) from error
        return _subgraph_response(result, req.detail)

    def build_execution_subgraph(self, request: ExecutionSubgraphRequest) -> dict:
        """只读计算依赖子图：每个 request.targets 必须包含精确 specificationId 和完整 context。复用 CalculationPlanner，不执行计算、事实查询或业务规则；一个目标阻塞不影响其他目标规划。analysisPlanReference 仅关联ID/版本，未验证确认或授予权限；不得用于绕过原执行工具的限制。"""
        req = _validated_request(ExecutionSubgraphRequest, request)
        try:
            if getattr(self, "_execution_subgraph_service", None) is None:
                self._execution_subgraph_service = ExecutionSubgraphService(self.ontology)
            targets = []
            for target in req.targets:
                c = target.context
                targets.append(ExecutionTarget(target.specificationId, CalculationContext(
                    c.datasetId, c.organizationId, c.organizationLevel, c.periodType, c.periodKey)))
            result = self._execution_subgraph_service.build_execution_subgraph(
                targets, analysis_plan_ref=req.analysisPlanReference.model_dump() if req.analysisPlanReference else None)
        except TraversalError as error:
            raise EvaluationError(str(error)) from error
        return _subgraph_response(result, req.detail)

    def calculate_specification(
        self, specification_id: str, dataset_id: str, organization_id: str,
        organization_level: str, period_type: str, period_key: str,
        simulate_pending: bool = False,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        """按唯一精确规格及完整计算上下文，利用本体公式和TiDB只读事实执行仿真；不得猜测规格、机构或期间；仅用户明确同意仿真及待确认公式时传simulate_pending=true。默认返回数值、精确事实及简明计算步骤，full仅技术审计。不替代年度考核评分，不执行规则及文档SQL。"""
        if detail not in ("summary","full"):
            raise EvaluationError("detail 必须为 summary 或 full")
        for value, maximum in ((specification_id,128),(dataset_id,64),(organization_id,64),
                               (organization_level,32),(period_type,32),(period_key,16)):
            if not isinstance(value,str) or not value or value.strip()!=value or len(value)>maximum:
                raise EvaluationError("必须提供有效且完整的规格及计算上下文")
        ctx=CalculationContext(dataset_id,organization_id,organization_level,period_type,period_key)
        ctx.validate()
        spec=self.ontology.entities["IndicatorSpecification"].get(specification_id)
        if spec is None:
            raise EvaluationError("未知指标规格；不自动选择相近规格")
        facts=DeferredFacts(lambda: self._make_facts(ctx))
        result=execute(self._make_executor(),facts,specification_id,ctx,
                       simulate_pending=simulate_pending)
        plan=result["plan"]
        success=result["status"] in SUCCESS
        raw_unit=None
        if result["status"]=="FACT_SIMULATION_COMPLETED":
            for row in result["fact_evidence"]:
                if row["fact_type"]=="specification" and tuple(row["identity"])==(specification_id,):
                    raw_unit=row["unit_code"]
        summary={
            "status":result["status"],"dataScope":"SIMULATION_ONLY",
            "source":result.get("source") if success else None,
            "context":plan["context"],"indicatorId":spec["indicatorId"],
            "specificationId":specification_id,"value":result.get("value") if success else None,
            "reportedFactUnitCode":raw_unit,"businessUnitStatus":"UNCONFIRMED",
            "businessRulesExecuted":False,"documentedSqlExecuted":False,
            "issues":plan["issues"],"warnings":plan.get("warnings",[]),
            "factEvidence":result["fact_evidence"],
            "calculationSteps":result["execution_trace"],
            "factDiagnostics":result["fact_diagnostics"],
            "unavailableInputs":result.get("unavailable_inputs",[]),
            "arithmeticMessage":result.get("message"),
            "notice":"仅仿真；公式输出单位及展示比例未在本工具确认，不自行缩放。业务规则未执行。缺失或冲突时不补零、不回退，不自行重算。",
        }
        if detail=="full":
            summary["technicalPlan"]=plan
        return _calculation_json_safe(summary)


def build_server(service=None, server_factory=None):
    if server_factory is None:
        from mcp.server.fastmcp import FastMCP
        server_factory = FastMCP
    service = service or PerformanceService()
    server = server_factory("branch-indicator-ontology")
    if callable(getattr(server, "resource", None)):
        @server.resource("ontology://application-policy")
        def application_policy() -> str:
            """Host-neutral ontology usage and business answer policy; optional reviewer defaults OFF."""
            return (ROOT / "analysis_app/ontology_application.md").read_text(encoding="utf-8")
    server.tool()(service.get_service_info)
    for name in KNOWLEDGE_TOOLS:
        server.tool()(getattr(service.ontology, name))
    for name in APPLICATION_TOOLS:
        server.tool()(getattr(service, name))
    for name in SUBGRAPH_TOOLS:
        server.tool()(getattr(service, name))
    for name in SEMANTIC_ANALYSIS_TOOLS:
        server.tool()(getattr(service, name))
    for name in PLAN_EXECUTION_TOOLS:
        server.tool()(getattr(service, name))
    for name in DATA_DISCOVERY_TOOLS:
        server.tool()(getattr(service, name))
    for name in MYSQL_DATA_TOOLS:
        server.tool()(getattr(service, name))
    for name in VALIDATION_TOOLS:
        server.tool()(getattr(service, name))
    return server


if __name__ == "__main__":
    build_server().run(transport="stdio")
