"""Project the technical ontology result into a business view and render it.

The presentation layer uses only registered facts. It does not evaluate
expressions, execute SQL, infer a missing formula, or select a specification.
"""
from collections import Counter
from dependency_view import spec_label

SPEC_TYPES = {"ASSESSMENT": "考核口径", "REVENUE_COMPOSITION": "收入构成口径"}
PERIODS = {
    "CURRENT_MONTH": "当月", "YEAR_TO_DATE": "本年累计",
    "ANNUAL_ASSESSMENT": "年度考核", "ANNUAL_AVERAGE": "年度平均",
    "ANNUAL_NET_CHANGE": "年度净增", "ANNUAL_NEW_COUNT": "年度新增",
    "THREE_YEAR_AVERAGE": "三年平均", "UNCONFIRMED": "期间待确认",
}
ORGS = {"BRANCH": "分公司", "BUSINESS_DEPARTMENT": "营业部及业务部门"}
PURPOSES = {
    "INDICATOR_ACTUAL": "指标实际值计算", "RULE_SUPPORT": "规则辅助计算",
    "TARGET_ALLOCATION": "目标分配计算", "INTERMEDIATE_VALUE": "中间量计算",
}
METHODS = {
    "QUERY_AGGREGATION": "查询并汇总报送数据",
    "DOCUMENTED_QUERY": "文档化技术查询",
    "EXPRESSION": "指标公式计算",
}
SELECTION = {
    "UNBOUND": "目前未登记该规格的主计算公式。",
    "UNIQUE": "当前有唯一主公式候选。",
    "MULTIPLE": "目前没有唯一主计算公式。",
}
SOURCE_STATES = {
    "DOCUMENTED_NOT_CONNECTED": "取数定义已登记，尚未连接数据库或执行验证。",
    "NOT_DOCUMENTED": "原始资料未登记技术查询。",
}
INTENTS = {"overview", "definition", "formula", "data_access"}


def unique(items):
    return list(dict.fromkeys(items))


def compact_expression(expression):
    return {
        "purpose": expression["purpose"],
        "purposeLabel": PURPOSES[expression["purpose"]],
        "formula": expression["sourceExpression"],
        "structureStatus": expression["structureStatus"],
        "reviewStatus": expression["source"]["reviewStatus"],
        "unresolvedTerms": [
            {"term": r["sourceTerm"], "candidateNames": r["candidateIndicatorNames"]}
            for r in expression["unresolved"]
        ],
        "unmappedInputs": unique(i["name"] for i in expression["inputs"] if not i["sources"] and not i.get("candidateSources")),
        "candidateMappedInputs": unique(i["name"] for i in expression["inputs"] if not i["sources"] and i.get("candidateSources")),
        "operandDependencies": [
            {"indicatorName": b["targetIndicatorName"],
             "targetLabel": spec_label(b["targetSpecification"]) if b["targetSpecification"] else None,
             "matchStatus": b["matchStatus"], "confirmationStatus": b["confirmationStatus"]}
            for b in expression.get("operandSpecificationBindings", [])
        ],
    }


def collect_data_access(technical):
    # One source row corresponds to one documented query binding.
    by_row = {b["source"]["row"]: b for b in technical["sourceBindings"]}
    paths = []
    for record in technical["sourceRecords"]:
        binding = by_row.get(record["row"])
        path = {
            "organization": record["organization"],
            "reportedSource": record["reportedSource"] or "未注明",
            "technicalQueryDocumented": bool(record["hasTechnicalQuery"]),
            "bindingStatus": binding["bindingStatus"] if binding else (
                "NOT_BOUND" if record["hasTechnicalQuery"] else "NOT_DOCUMENTED"
            ),
        }
        if binding:
            # only surface explicit human-readable operation metadata
            if binding.get("aggregation"):
                path["aggregation"] = binding["aggregation"]
            if binding.get("organizationCondition"):
                path["organizationCondition"] = binding["organizationCondition"]
        paths.append(path)
    return {
        "method": technical["valueMethod"],
        "methodLabel": METHODS[technical["valueMethod"]],
        "sourceBindingStatus": technical["sourceBindingStatus"],
        "sourceStatusLabel": SOURCE_STATES[technical["sourceBindingStatus"]],
        "bindingCount": technical["sourceBindingCoverage"]["boundRecords"],
        "paths": paths,
    }


def make_business_view(technical, intent):
    if intent not in INTENTS:
        raise ValueError(f"未知查询意图: {intent}")
    spec = technical["specification"]
    candidates = [compact_expression(e) for e in technical["candidates"]]
    auxiliary = [compact_expression(e) for e in technical["supportingExpressions"]]
    rules = [
        {"category": r["sourceRuleCategory"], "content": r["ruleContent"],
         "reviewStatus": r["ruleStatus"]}
        for r in technical["rules"]
    ]
    accesses = collect_data_access(technical)
    review = Counter(r["reviewStatus"] for r in rules)
    value_status = technical["selectionStatus"]
    summary = {
        "indicator": spec["indicatorName"],
        "specificationId": spec["specificationId"],
        "intent": intent,
        "scope": {
            "type": SPEC_TYPES.get(spec["specificationType"], spec["specificationType"]),
            "period": PERIODS.get(spec["periodType"], spec["periodType"]),
            "organization": [ORGS.get(x, x) for x in spec["organizationScope"]["levels"]],
            "scenario": spec["businessScenario"],
            "updateFrequency": "按月更新" if spec["updateFrequency"] == "MONTHLY" else spec["updateFrequency"],
        },
        "calculation": {
            "selectionStatus": value_status,
            "selectionLabel": SELECTION[value_status],
            "valueMethod": technical["valueMethod"],
        },
        "readiness": {
            "ruleReviewCounts": dict(review),
            "actualValueReturned": False,
            "executionStatus": "NOT_EXECUTED",
        },
    }
    # Avoid presenting secondary facts the caller did not request.
    if intent in {"overview", "formula"}:
        summary["calculation"].update({"formulas": candidates, "supportingExpressions": auxiliary})
        summary["readiness"]["mainFormulaReviewPending"] = any(
            e["reviewStatus"] != "已确认" for e in candidates
        )
        summary["readiness"]["unresolvedTerms"] = unique(
            u["term"] for e in candidates + auxiliary for u in e["unresolvedTerms"]
        )
        summary["readiness"]["unmappedInputs"] = unique(
            name for e in candidates + auxiliary for name in e["unmappedInputs"]
        )
        summary["readiness"]["candidateMappedInputs"] = unique(name for e in candidates + auxiliary for name in e["candidateMappedInputs"])
    if intent != "data_access":
        summary["businessRules"] = rules
    if intent in {"overview", "data_access"}:
        summary["dataAccess"] = accesses
    return summary


def cell(text):
    return str(text).replace("|", r"\|").replace("\n", " ").replace("\r", " ")


def render_business_answer(view):
    """A stable, concise Markdown presentation; not an LLM-generated opinion."""
    intent = view["intent"]
    scope = view["scope"]
    calc = view["calculation"]
    label = f"{view['indicator']}（{scope['type']} · {scope['period']}）"
    if intent == "definition":
        lines = [f"**{label}**", "",
                 f"业务场景：{scope['scenario']}；适用机构：{'、'.join(scope['organization'])}；{scope['updateFrequency']}。"]
    else:
        data = view.get("dataAccess")
        conclusion = f"{label}："
        if data:
            conclusion += data["methodLabel"] + "；"
        conclusion += calc["selectionLabel"]
        if not data and calc["selectionStatus"] == "UNBOUND":
            conclusion += "当前登记的取值方式为" + METHODS[calc["valueMethod"]] + "。"
        lines = [f"**结论：** {conclusion}"]
    displayed = set()
    if intent in {"overview", "formula"}:
        formulas, auxiliaries = calc["formulas"], calc["supportingExpressions"]
        if formulas or auxiliaries:
            lines += ["", "### 计算公式"]
            for i, expression in enumerate(formulas, 1):
                prefix = f"候选公式 {i}：" if len(formulas) > 1 else ""
                lines += ["", prefix + expression["formula"]]
                displayed.add(expression["formula"])
            for expression in auxiliaries:
                lines += ["", f"**{expression['purposeLabel']}（非指标实际值）：** {expression['formula']}"]
                displayed.add(expression["formula"])
            # Direct dependency details stay short; multi-level traversal is a separate tool.
            for i,e in enumerate(formulas + auxiliaries,1):
                deps=e["operandDependencies"]
                if not deps:
                    continue
                prefix = f"表达式 {i}：" if len(formulas)+len(auxiliaries)>1 else ""
                matched=unique(d["targetLabel"] for d in deps if d["targetLabel"])
                gaps=unique(d["indicatorName"]+("（缺少兼容规格）" if d["matchStatus"]=="NO_COMPATIBLE_SPECIFICATION" else "（多个兼容规格）") for d in deps if not d["targetLabel"])
                if matched:
                    note="；其中存在待业务确认的绑定" if any(d["targetLabel"] and d["confirmationStatus"]!="CONFIRMED" for d in deps) else ""
                    lines += ["", prefix+"依赖规格："+"；".join(matched)+note+"。"]
                if gaps:
                    lines += ["",prefix+"规格缺口："+"；".join(gaps)+"。"]
            term_options = {}
            for e in formulas + auxiliaries:
                for term in e["unresolvedTerms"]:
                    term_options.setdefault(term["term"], [])
                    term_options[term["term"]].extend(term["candidateNames"])
            if term_options:
                lines += ["", "待确认术语：" + "；".join(
                    term + "（候选：" + "、".join(unique(names)) + "）"
                    for term, names in term_options.items()
                ) + "。"]
    rules = view.get("businessRules", [])
    # A formula's original source may already contain the complete rule text.
    # Do not repeat an identical sentence; retain its review state below.
    remaining = [r for r in rules if r["content"] not in displayed]
    if remaining:
        lines += ["", "### 业务规则", ""]
        if len(remaining) == 1:
            lines.append(remaining[0]["content"])
        else:
            lines += ["| 类型 | 规则 |", "|---|---|"]
            lines += [f"| {cell(r['category'])} | {cell(r['content'])} |" for r in remaining]
    if intent in {"overview", "data_access"}:
        data = view["dataAccess"]
        lines += ["", "### 取数路径", "", "| 机构 | 来源及处理 |", "|---|---|"]
        for x in data["paths"]:
            description = x["reportedSource"]
            if x.get("aggregation") == "SUM":
                description += "，按已登记定义求和汇总"
            if x.get("organizationCondition"):
                description += "；" + x["organizationCondition"]
            if x["bindingStatus"] == "NOT_DOCUMENTED":
                description += "（原记录无技术查询）"
            elif x["bindingStatus"] == "NOT_BOUND":
                description += "（技术查询尚未绑定）"
            lines.append(f"| {cell(x['organization'])} | {cell(description)} |")
        lines += ["", data["sourceStatusLabel"]]
    notes = []
    readiness = view["readiness"]
    if rules and readiness["ruleReviewCounts"].get("PENDING_BUSINESS_CONFIRMATION", 0):
        notes.append("相关业务规则包含待业务确认项")
    if intent in {"overview", "formula"}:
        if readiness.get("mainFormulaReviewPending"):
            notes.append("主公式候选尚未全部获得业务确认")
        if readiness.get("unmappedInputs"):
            notes.append("基础计算输入存在未映射来源")
        if readiness.get("candidateMappedInputs"):
            notes.append("部分基础输入已有候选资源，尚未确认正式来源")
    if intent == "definition" and not rules:
        notes.append("当前规格未登记独立业务规则，不能补造具体口径")
    if intent != "definition":
        notes.append("本次为本体知识查询，未计算或取得实际数值")
    if notes:
        lines += ["", "**说明：** " + "；".join(notes) + "。"]
    return "\n".join(lines)
