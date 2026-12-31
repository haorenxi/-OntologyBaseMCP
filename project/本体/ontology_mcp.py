"""Read-only branch indicator ontology queries and MCP stdio entry point."""
import json
from collections import defaultdict, Counter
from pathlib import Path
from typing import Literal
from business_view import make_business_view, render_business_answer
from dependency_view import (direct_bindings, dependency_trace, impact_trace, render_impact,
                             make_dependency_business_view, render_dependency_business_view,
                             FULL_MAX_RESPONSE_BYTES)

SERVICE_VERSION = "3.1.0-business-closure"
BASE = Path(__file__).resolve().parent
DATA = BASE.parent / "指标"
META = DATA / "01_指标本体与基础元数据"
SEM = DATA / "指标业务语义与规则"
CALC = BASE / "计算定义"


def read(folder, name):
    return json.loads((folder / (name + ".json")).read_text(encoding="utf-8-sig"))


class Ontology:
    def __init__(self):
        from mapping_loader import MappingLoader
        graph = MappingLoader(BASE.parent).load()
        self.entities, self.relations = graph.entities, graph.relations
        self.forward, self.reverse = graph.forward, graph.reverse
        self.entity_sources, self.relation_sources = graph.entity_sources, graph.relation_sources
        formulas = read(CALC, "indicator_calculation_expressions")
        source_catalog = read(DATA / "数据源映射", "data_source_bindings")
        self.specification_bindings = source_catalog.get("specificationBindings", {})
        self.methods = {}
        for method in formulas["calculationMethods"]:
            sid = method["specificationId"]
            if sid in self.methods:
                raise ValueError(f"重复计算方式: {sid}")
            self.methods[sid] = method
            specification = self.entities["IndicatorSpecification"][sid]
            if specification.get("valueMethod") != method["method"]:
                raise ValueError(f"规格取值方法映射不一致: {sid}")
            for eid in method["expressionIds"] + method["supportingExpressionIds"]:
                expression = self.entities["CalculationExpression"][eid]
                if (expression["indicatorId"] != specification["indicatorId"]
                        or sid not in expression["applicableSpecificationIds"]):
                    raise ValueError(f"公式指标与规格不一致: {eid}")
            binding_ids = [b["bindingId"] for b in self.specification_bindings.get(sid, [])]
            if method["sourceBindingIds"] != binding_ids:
                raise ValueError(f"规格的取数绑定不一致: {sid}")
        if self.methods.keys() != self.entities["IndicatorSpecification"].keys():
            raise ValueError("计算方式目录与统计规格目录不一致")
        # Documentary query bindings are distinct from connected physical data sources.
        for sid, records in self.specification_bindings.items():
            method = self.methods[sid]
            expected = {r["row"]: r for r in method["sourceRecords"] if r["hasTechnicalQuery"]}
            if len(records) != len(expected):
                raise ValueError(f"规格 SQL 绑定未覆盖原始记录: {sid}")
            seen_rows = set()
            for binding in records:
                key = binding["bindingId"]
                row = binding["source"]["row"]
                if row in seen_rows or expected.get(row) != binding["source"]:
                    raise ValueError(f"规格 SQL 来源不一致: {sid}/{row}")
                if self.entities["SpecificationSourceBinding"].get(key) != binding:
                    raise ValueError(f"规格取数绑定映射不一致: {key}")
                if not binding["technicalQuery"].strip():
                    raise ValueError(f"空技术查询: {key}")
                seen_rows.add(row)
        for sid, method in self.methods.items():
            if any(r["hasTechnicalQuery"] for r in method["sourceRecords"]) and not self.specification_bindings.get(sid):
                raise ValueError(f"规格缺少原始 SQL 绑定: {sid}")
        # P2.4: validate canonical operand bindings before admitting graph edges.
        from 校验工具.validate_operand_bindings import OntologyContext
        operand_catalog = read(CALC, "operand_specification_bindings")
        issues = OntologyContext(BASE.parent).validate(operand_catalog)
        if issues:
            raise ValueError("Invalid operand specification bindings: " + "; ".join(issues))
        for did in source_catalog["bindings"]:
            if did not in self.entities["CalculationDataInput"]:
                raise ValueError(f"未知输入: {did}")
        for rid, rule in self.entities["BusinessRule"].items():
            for eid in rule.get("formalizationRefs", []):
                if self.entities["CalculationExpression"][eid]["indicatorId"] != rule["indicatorId"]:
                    raise ValueError(f"规则形式化引用指标不一致: {rid}/{eid}")
        self.unresolved = {r["unresolvedReferenceId"]: r for r in formulas["unresolvedReferences"]}
        from resource_binding import load_registry
        load_registry(self)

    def link(self, relation, start, end, **attributes):
        r = self.relations[relation]
        if start not in self.entities[r["fromType"]] or end not in self.entities[r["toType"]]:
            raise ValueError(f"无效引用: {relation} {start} → {end}")
        self.forward[relation, start].append((end, attributes))
        self.reverse[relation, end].append((start, attributes))

    def find_indicators(self, keyword: str = "", domain: str = "") -> list:
        """按名称或 ID 搜索指标概念，可按主次领域筛选；不是机构、客户等业务对象查询。开放式经营评价优先 prepare_business_analysis；无需重复查询领域名称与ID。"""
        hits = []
        for iid, i in self.entities["IndicatorConcept"].items():
            domains = [dict(domainId=d, domainName=self.entities["BusinessDomain"][d]["domainName"], **attr)
                       for d, attr in self.forward["BELONGS_TO", iid]]
            if domain and not any(domain in (d["domainId"], d["domainName"]) for d in domains):
                continue
            if keyword.casefold() in (iid + " " + i["indicatorName"]).casefold():
                hits.append(dict(indicatorId=iid, indicatorName=i["indicatorName"], domains=domains))
        return hits

    def get_indicator_specifications(self, indicator_id: str) -> list:
        """列出指标的统计规格、业务场景、机构范围和期间。"""
        if indicator_id not in self.entities["IndicatorConcept"]:
            raise ValueError(f"未知指标: {indicator_id}")
        return [self.entities["IndicatorSpecification"][s]
                for s, _ in self.forward["HAS_SPECIFICATION", indicator_id]]

    def get_service_info(self) -> dict:
        """确认当前服务版本、实际项目目录及数据规模；升级或版本疑似不一致时调用。"""
        return {
            "service": "branch-indicator-ontology",
            "serviceVersion": SERVICE_VERSION,
            "projectRoot": str(BASE.parent),
            "manifestVersion": read(DATA, "manifest")["version"],
            "indicatorCount": len(self.entities["IndicatorConcept"]),
            "specificationCount": len(self.entities["IndicatorSpecification"]),
            "documentaryBindingCount": len(self.entities["SpecificationSourceBinding"]),
            "operandBindingCount": len(self.entities["OperandSpecificationBinding"]),
            "operandBindingStatusCounts": dict(Counter(b["matchStatus"] for b in self.entities["OperandSpecificationBinding"].values())),
            "databaseExecutionSupported": False,
            "defaultView": "BUSINESS",
            "tools": ["get_service_info", "find_indicators", "get_indicator_specifications",
                      "explain_calculation", "explain_calculation_technical", "trace_dependencies", "trace_impact"],
        }

    def explain_calculation(
        self,
        specification_id: str,
        intent: Literal["overview", "definition", "formula", "data_access"] = "overview",
        output_format: Literal["markdown", "structured"] = "markdown",
    ) -> dict:
        """业务查询默认工具。按精确统计规格生成固定格式的中文业务回答。

        intent: overview=公式及取数综合解释；definition=指标口径；
        formula=主公式、辅助表达式及规则；data_access=实际值取数路径。
        默认 markdown 返回 answerMarkdown，直接呈现，可按用户范围删减，
        不补充未要求的技术细节、不重复检索旧文件。
        需要机器可读业务字段时使用 structured。技术追溯另用
        explain_calculation_technical。仅知识查询，未执行SQL或公式。
        """
        view = make_business_view(self.explain_calculation_technical(specification_id), intent)
        if output_format == "markdown":
            return {"view": "BUSINESS", "serviceVersion": SERVICE_VERSION,
                    "specificationId": specification_id, "intent": intent,
                    "answerMarkdown": render_business_answer(view)}
        if output_format == "structured":
            return {"view": "BUSINESS", "serviceVersion": SERVICE_VERSION, **view}
        raise ValueError(f"未知输出格式: {output_format}")

    def explain_calculation_technical(self, specification_id: str) -> dict:
        """仅用于技术追溯：返回原有完整规格、候选公式、节点和规则、来源行及绑定元数据。

        不执行 SQL，默认不返回 technicalQuery 正文。业务问数请使用
        explain_calculation；只有用户要求 ID、运算树、来源行或工具验证时
        才调用本工具。selectionStatus 仅代表主公式候选数量。
        """
        spec = self.entities["IndicatorSpecification"].get(specification_id)
        if spec is None:
            raise ValueError(f"未知规格: {specification_id}")
        method = self.methods[specification_id]
        candidates = [self.describe_expression(eid, specification_id)
                      for eid, attr in self.forward["USES_EXPRESSION", specification_id]
                      if attr.get("role") == "MAIN"]
        supporting = [self.describe_expression(eid, specification_id) for eid in method["supportingExpressionIds"]]
        sources = [
            {k: v for k, v in self.entities["SpecificationSourceBinding"][key].items()
             if k != "technicalQuery"}
            for key, _ in self.forward["HAS_SOURCE_BINDING", specification_id]
        ]
        documented_count = sum(r["hasTechnicalQuery"] for r in method["sourceRecords"])
        source_status = "DOCUMENTED_NOT_CONNECTED" if sources else "NOT_DOCUMENTED"
        rules = [self.entities["BusinessRule"][r] for r, _ in self.reverse["APPLIES_TO", specification_id]]
        status = {0: "UNBOUND", 1: "UNIQUE"}.get(len(candidates), "MULTIPLE")
        return dict(specification=spec, selectionStatus=status, rules=rules, candidates=candidates,
                    valueMethod=method["method"], sourceRecords=method["sourceRecords"],
                    sourceBindings=sources, sourceBindingStatus=source_status,
                    sourceBindingCoverage={"documentedRecords": documented_count,
                                           "boundRecords": len(sources)},
                    supportingExpressions=supporting)

    def trace_dependencies(
        self, specification_id: str, max_depth: int | Literal["all"] = 1,
        output_format: Literal["markdown", "structured"] = "structured",
        view: Literal["BUSINESS", "TECHNICAL"] = "BUSINESS",
    ) -> dict:
        """查询精确统计规格的公式依赖。未特别要求时只查直接依赖（默认1层）。
        BUSINESS 默认返回轻量结构化业务知识（含精确规格ID、公式、状态及覆盖范围）；
        markdown 是同一业务知识的可读格式。只有明确审计需求才使用
        view=TECHNICAL, output_format=structured。支持整数1至5层；仅明确要求完整依赖链时传 max_depth="all"。
        未展开边界不代表必须继续查询；已有缺口与未确认状态不需重复核对。
        只沿正式登记目标规格边，不执行实际计算或取数。
        """
        if view not in ("BUSINESS", "TECHNICAL"):
            raise ValueError(f"未知视图: {view}")
        if output_format not in ("markdown", "structured"):
            raise ValueError(f"未知输出格式: {output_format}")
        if view == "TECHNICAL" and output_format != "structured":
            raise ValueError("TECHNICAL 仅支持 structured")
        result = dependency_trace(self, specification_id, max_depth)
        if view == "TECHNICAL":
            response = {"view":"TECHNICAL","serviceVersion":SERVICE_VERSION,**result}
        else:
            business = make_dependency_business_view(result)
            if output_format == "structured":
                response = {"serviceVersion": SERVICE_VERSION, **business}
            else:
                response = {"view":"BUSINESS","serviceVersion":SERVICE_VERSION,
                            "specificationId":specification_id,
                            "answerMarkdown":render_dependency_business_view(business)}
        if max_depth == "all":
            payload_bytes = len(json.dumps(response,ensure_ascii=False,
                                           separators=(",",":")).encode("utf-8"))
            if payload_bytes > FULL_MAX_RESPONSE_BYTES:
                raise ValueError(
                    f"RESPONSE_TOO_LARGE: {payload_bytes} bytes > {FULL_MAX_RESPONSE_BYTES}; "
                    f"expanded={len(result['expandedSpecifications'])}; "
                    "缩小查询范围或选用 BUSINESS；不自动返回部分闭包。")
        return response

    def trace_impact(
        self, indicator_id: str, specification_id: str = "", max_depth: int = 3,
        output_format: Literal["markdown", "structured"] = "markdown",
    ) -> dict:
        """反向追溯指标可能影响的公式路径。默认概念范围，最多五层。
        概念范围分别检查登记的目标规格、规格匹配缺口及未解析术语候选。
        如明确 specification_id，则仅沿确切登记的目标边，不把不兼容候选当依赖。
        结果是潜在公式路径，不代表实际数值影响或全部取数路径失效。
        """
        result = impact_trace(self, indicator_id, specification_id, max_depth)
        if output_format == "markdown":
            return {"view":"BUSINESS","serviceVersion":SERVICE_VERSION,
                    "indicatorId":indicator_id,"answerMarkdown":render_impact(result)}
        if output_format == "structured":
            return {"view":"TECHNICAL","serviceVersion":SERVICE_VERSION,**result}
        raise ValueError(f"未知输出格式: {output_format}")

    def describe_expression(self, expression_id, specification_id=None):
        expression = self.entities["CalculationExpression"][expression_id]
        inputs = [
            dict(dataInputId=did, **attributes,
                 name=self.entities["CalculationDataInput"][did]["dataInputName"],
                 sources=[self.entities["DataSource"][k] for k, a in self.forward["BOUND_TO", did] if a.get("confirmationStatus")=="CONFIRMED"],
                 candidateSources=[{**self.entities["DataSource"][k], "binding":a} for k, a in self.forward["BOUND_TO", did] if a.get("confirmationStatus")=="CANDIDATE_ONLY"])
            for did, attributes in self.forward["USES_INPUT", expression_id]
        ]
        indicators = [
            dict(indicatorId=iid, name=self.entities["IndicatorConcept"][iid]["indicatorName"],
                 **attributes)
            for iid, attributes in self.forward["USES_INDICATOR", expression_id]
        ]
        result = dict(
            expressionId=expression_id, purpose=expression["purpose"],
            structureStatus=expression["structureStatus"],
            sourceExpression=expression["sourceExpression"], source=expression["source"],
            expressionTree=expression.get("expressionTree"), inputs=inputs, indicators=indicators,
            unresolved=[self.unresolved[ref["unresolvedReferenceId"]]
                        for ref in expression["unresolvedRefs"]],
        )
        if specification_id is not None:
            result["operandSpecificationBindings"] = direct_bindings(self, specification_id, expression_id)
        return result


if __name__ == "__main__":
    from mcp.server.fastmcp import FastMCP
    ontology = Ontology()
    server = FastMCP("branch-indicator-ontology")
    server.tool()(ontology.get_service_info)
    server.tool()(ontology.find_indicators)
    server.tool()(ontology.get_indicator_specifications)
    server.tool()(ontology.explain_calculation)
    server.tool()(ontology.explain_calculation_technical)
    server.tool()(ontology.trace_dependencies)
    server.tool()(ontology.trace_impact)
    server.run(transport="stdio")
