"""Read-only dependency/impact projections over validated P2.4 facts.

No SQL, execution, automatic specification selection or business confirmation.
Missing targets and unresolved terms remain distinct from registered target edges.
"""
from collections import defaultdict, deque

PERIODS = {
    "CURRENT_MONTH":"当月", "YEAR_TO_DATE":"本年累计", "ANNUAL_ASSESSMENT":"年度考核",
    "ANNUAL_AVERAGE":"年度平均", "ANNUAL_NET_CHANGE":"年度净增",
    "ANNUAL_NEW_COUNT":"年度新增", "THREE_YEAR_AVERAGE":"三年平均", "UNCONFIRMED":"期间待确认",
}
TYPES = {"ASSESSMENT":"考核口径", "REVENUE_COMPOSITION":"收入构成口径"}

def spec_label(spec):
    return f"{spec['indicatorName']}（{TYPES.get(spec['specificationType'],spec['specificationType'])}·{PERIODS.get(spec['periodType'],spec['periodType'])}）"

def get_spec(o, sid):
    if sid not in o.entities["IndicatorSpecification"]:
        raise ValueError(f"未知规格: {sid}")
    return o.entities["IndicatorSpecification"][sid]

def bound_depth(value):
    if type(value) is not int or not 1 <= value <= 5:
        raise ValueError("max_depth 必须为1至5的整数")
    return value

def expression_role(o, sid, eid):
    method = o.methods[sid]
    if eid in method["expressionIds"]:
        return "MAIN_CANDIDATE"
    if eid in method["supportingExpressionIds"]:
        return "SUPPORTING"
    raise ValueError(f"表达式不适用该规格: {sid}/{eid}")

def direct_bindings(o, sid, eid):
    """One record per explicit indicator operand, with registered target only."""
    expression_role(o,sid,eid)
    result=[]
    for bid,_ in o.forward["HAS_OPERAND_BINDING",sid]:
        row=o.entities["OperandSpecificationBinding"][bid]
        if row["expressionId"]!=eid:
            continue
        target=row["targetSpecificationId"]
        result.append({
            **row,
            "targetIndicatorName":o.entities["IndicatorConcept"][row["targetIndicatorId"]]["indicatorName"],
            "targetSpecification":get_spec(o,target) if target is not None else None,
            "candidateSpecifications":[get_spec(o,x["specificationId"]) for x in row["candidateEvaluations"]],
        })
    return result

def direct_context(o,sid):
    spec=get_spec(o,sid);method=o.methods[sid]
    groups=[]
    for eid in method["expressionIds"]+method["supportingExpressionIds"]:
        expression=o.entities["CalculationExpression"][eid]
        role=expression_role(o,sid,eid)
        groups.append({
            "expressionId":eid,"role":role,"purpose":expression["purpose"],
            "formula":expression["sourceExpression"],"formulaReviewStatus":expression["source"]["reviewStatus"],
            "bindings":direct_bindings(o,sid,eid),
            "unresolvedTerms":[{**o.unresolved[r["unresolvedReferenceId"]],"nodeId":r["nodeId"]} for r in expression["unresolvedRefs"]],
            "inputs":[{"dataInputId":r["dataInputId"],"nodeId":r["nodeId"],
                       "name":o.entities["CalculationDataInput"][r["dataInputId"]]["dataInputName"],
                       "sourceMapped":any(a.get("confirmationStatus")=="CONFIRMED" for _,a in o.forward["BOUND_TO",r["dataInputId"]]),
                       "candidateSourceBindings":[a["resourceBindingId"] for _,a in o.forward["BOUND_TO",r["dataInputId"]] if a.get("confirmationStatus")=="CANDIDATE_ONLY"]}
                      for r in expression["dataInputRefs"]]
        })
    count=len(method["expressionIds"])
    return {"specification":spec,"valueMethod":method["method"],
            "selectionStatus":{0:"UNBOUND",1:"UNIQUE"}.get(count,"MULTIPLE"),
            "documentarySourceBindingCount":len(o.specification_bindings.get(sid,[])),
            "expressionGroups":groups}


# Full traversal is explicit; finite integer requests retain their old contract.
FULL_MAX_SPECIFICATIONS = 200
FULL_MAX_OPERANDS = 1000
FULL_MAX_RESPONSE_BYTES = 64 * 1024


def _cycle_components(adjacency):
    """Return deterministic cyclic SCCs; a shared descendant is not a cycle."""
    index, low, active, stack, result = {}, {}, set(), [], []

    def visit(node):
        index[node] = low[node] = len(index)
        stack.append(node)
        active.add(node)
        for child in sorted(adjacency.get(node, ())):
            if child not in index:
                visit(child)
                low[node] = min(low[node], low[child])
            elif child in active:
                low[node] = min(low[node], index[child])
        if low[node] == index[node]:
            component = []
            while True:
                value = stack.pop()
                active.remove(value)
                component.append(value)
                if value == node:
                    break
            if len(component) > 1 or node in adjacency.get(node, ()):
                result.append(sorted(component))

    for node in sorted(adjacency):
        if node not in index:
            visit(node)
    return sorted(result)


def full_dependency_trace(o, sid, *, max_nodes=FULL_MAX_SPECIFICATIONS,
                          max_operands=FULL_MAX_OPERANDS):
    """BFS over registered non-null targets, preserving every expression group.

    Limits fail closed: no partial closure is passed off as complete.
    The exception reports the counters so callers know to narrow the query.
    """
    root = get_spec(o, sid)
    distances = {sid: 0}
    queue = deque([sid])
    expanded = []
    adjacency = defaultdict(set)
    operands = 0

    def limit(reason):
        raise ValueError(
            f"LIMIT_REACHED: {reason}; discovered={len(distances)}, "
            f"expanded={len(expanded)}, scannedOperandRecords={operands}; "
            "未完成完整闭包，请缩小查询范围。")

    if max_nodes < 1:
        limit("specification limit")
    while queue:
        current = queue.popleft()
        ctx = direct_context(o, current)
        adjacency[current]  # includes isolated and terminal nodes
        # Count formula operand binding records, including null targets.
        for group in ctx["expressionGroups"]:
            for binding in group["bindings"]:
                operands += 1
                if operands > max_operands:
                    limit("operand limit")
                target = binding["targetSpecificationId"]
                if target is None:
                    continue
                adjacency[current].add(target)
                if target not in distances:
                    if len(distances) >= max_nodes:
                        limit("specification limit")
                    distances[target] = distances[current] + 1
                    queue.append(target)
        expanded.append({"depth": distances[current], **ctx})
    return {"traceKind":"DEPENDENCIES","rootSpecification":root,"maxDepth":"all",
            "expandedSpecifications":expanded,"frontierSpecifications":[],
            "cycleComponents":_cycle_components(adjacency),
            "traversalPolicy":"ALL_REGISTERED_CANDIDATE_AND_SUPPORTING_EXPRESSIONS",
            "executionStatus":"NOT_EXECUTED"}


def dependency_trace(o,sid,max_depth):
    if max_depth == "all":
        return full_dependency_trace(o,sid)
    depth=bound_depth(max_depth);root=get_spec(o,sid)
    distances={sid:0};queue=deque([sid]);expanded=[];frontier=set()
    while queue:
        current=queue.popleft();level=distances[current]
        if level>=depth:
            frontier.add(current)
            continue
        ctx=direct_context(o,current)
        expanded.append({"depth":level,**ctx})
        for group in ctx["expressionGroups"]:
            for b in group["bindings"]:
                target=b["targetSpecificationId"]
                if target is not None and target not in distances:
                    distances[target]=level+1;queue.append(target)
    # Each registered edge is kept with its expression and node; BFS expands
    # each specification at shortest distance only, including alternate formulas.
    return {"traceKind":"DEPENDENCIES","rootSpecification":root,"maxDepth":depth,
            "expandedSpecifications":expanded,
            "frontierSpecifications":[get_spec(o,x) for x in sorted(frontier)],
            "traversalPolicy":"ALL_REGISTERED_CANDIDATE_AND_SUPPORTING_EXPRESSIONS",
            "executionStatus":"NOT_EXECUTED"}

def impact_trace(o,indicator_id,specification_id,max_depth):
    depth=bound_depth(max_depth)
    if indicator_id not in o.entities["IndicatorConcept"]:
        raise ValueError(f"未知指标: {indicator_id}")
    if specification_id:
        target=get_spec(o,specification_id)
        if target["indicatorId"]!=indicator_id:
            raise ValueError("规格不属于指定指标")
    else:
        target=None
    reverse=defaultdict(list);seeds=defaultdict(list)
    for b in o.entities["OperandSpecificationBinding"].values():
        sid=b["ownerSpecificationId"];eid=b["expressionId"];t=b["targetSpecificationId"]
        edge={"ownerSpecificationId":sid,"expressionId":eid,"nodeId":b["nodeId"],
              "bindingId":b["bindingId"],"targetSpecificationId":t,
              "targetIndicatorId":b["targetIndicatorId"],"matchStatus":b["matchStatus"],
              "confirmationStatus":b["confirmationStatus"],"role":expression_role(o,sid,eid),
              "purpose":o.entities["CalculationExpression"][eid]["purpose"]}
        if t is not None:
            reverse[t].append(edge)
        if b["targetIndicatorId"]!=indicator_id:
            continue
        # Exact-spec impact must use only recorded edges, never incompatible candidates.
        if specification_id and t!=specification_id:
            continue
        cause={"kind":"REGISTERED_TARGET" if t is not None else "UNBOUND_SPECIFICATION",**edge}
        seeds[sid].append(cause)
    if not specification_id:
        # At concept level an unresolved term may list this indicator as a candidate.
        # That is a potential issue, not an actual indicator identity or target edge.
        for sid,method in o.methods.items():
            for eid in method["expressionIds"]+method["supportingExpressionIds"]:
                expr=o.entities["CalculationExpression"][eid]
                for ref in expr["unresolvedRefs"]:
                    u=o.unresolved[ref["unresolvedReferenceId"]]
                    if indicator_id in u["candidateIndicatorIds"]:
                        seeds[sid].append({"kind":"UNRESOLVED_TERM_CANDIDATE","ownerSpecificationId":sid,
                            "expressionId":eid,"nodeId":ref["nodeId"],"unresolvedReferenceId":u["unresolvedReferenceId"],
                            "sourceTerm":u["sourceTerm"],"role":expression_role(o,sid,eid),"purpose":expr["purpose"]})
    # Trace per reason kind, preserving whether each path starts from a 
    # registered dependency, unbound specification, or ambiguous term.
    impacts={}
    for kind in ("REGISTERED_TARGET","UNBOUND_SPECIFICATION","UNRESOLVED_TERM_CANDIDATE"):
        distances={sid:1 for sid,cs in seeds.items() if any(c["kind"]==kind for c in cs)}
        queue=deque(sorted(distances));via=defaultdict(list)
        while queue:
            sid=queue.popleft()
            if distances[sid]>=depth:continue
            for edge in reverse.get(sid,[]):
                owner=edge["ownerSpecificationId"]
                next_level=distances[sid]+1
                if owner not in distances:
                    distances[owner]=next_level;queue.append(owner)
                if distances[owner]==next_level:via[owner].append(edge)
        impacts[kind]=[{"specification":get_spec(o,sid),"depth":d,
                        "directCauses":[c for c in seeds.get(sid,[]) if c["kind"]==kind],
                        "viaEdges":via[sid]} for sid,d in sorted(distances.items(),key=lambda x:(x[1],x[0]))]
    return {"traceKind":"IMPACT","indicatorId":indicator_id,
            "indicatorName":o.entities["IndicatorConcept"][indicator_id]["indicatorName"],
            "targetSpecification":target,"maxDepth":depth,"impactGroups":impacts,
            "potentialAffectedSpecificationCount":len({i["specification"]["specificationId"] for rows in impacts.values() for i in rows}),
            "traversalPolicy":"POTENTIAL_FORMULA_PATHS_ONLY","executionStatus":"NOT_EXECUTED"}

def render_dependencies(result):
    root=result["rootSpecification"]
    lines=[f"**结论：** {spec_label(root)}的公式依赖（最多追溯 {result['maxDepth']} 层）。"]
    for ctx in result["expandedSpecifications"]:
        groups=ctx["expressionGroups"]
        lines+=["",f"### {spec_label(ctx['specification'])} · 第{ctx['depth']}层" if ctx["depth"] else "### 直接依赖"]
        if ctx["selectionStatus"]=="UNBOUND":
            lines.append("未登记主公式。"+("另有已登记文档取数路径（未执行）。" if ctx["documentarySourceBindingCount"] else ""))
        elif ctx["selectionStatus"]=="MULTIPLE":
            lines.append("有多个主公式候选，未自动选择。")
        for index,g in enumerate(groups,1):
            role="辅助计算（非实际值）" if g["role"]=="SUPPORTING" else "主公式候选"
            if len(groups)>1:lines.append(f"- {role} {index}：{g['formula']}")
            elif g["role"]=="SUPPORTING":lines.append(f"- {role}：{g['formula']}")
            matched=[spec_label(b["targetSpecification"]) for b in g["bindings"] if b["targetSpecification"]]
            gaps=[b["targetIndicatorName"]+("（缺少兼容规格）" if b["matchStatus"]=="NO_COMPATIBLE_SPECIFICATION" else "（多个兼容规格，尚未选定）") for b in g["bindings"] if not b["targetSpecification"]]
            if matched:
                note="；存在待业务确认的绑定" if any(b["targetSpecification"] and b["confirmationStatus"]!="CONFIRMED" for b in g["bindings"]) else ""
                lines.append("- 规格匹配："+ "；".join(dict.fromkeys(matched))+note+"。")
            if gaps:lines.append("- 规格缺口："+ "；".join(dict.fromkeys(gaps))+"。")
            if g["unresolvedTerms"]:lines.append("- 术语待确认："+"；".join(dict.fromkeys(u["sourceTerm"] for u in g["unresolvedTerms"]))+"。")
            if g["inputs"]:lines.append("- 基础输入："+"、".join(dict.fromkeys(i["name"]+("（候选来源待确认）" if i.get("candidateSourceBindings") else "（来源未映射）" if not i["sourceMapped"] else "") for i in g["inputs"]))+"。")
        if ctx["documentarySourceBindingCount"] and groups and ctx["selectionStatus"]!="UNBOUND":lines.append("另有已登记文档取数路径；公式缺口不等于取数路径不存在。")
    if result["frontierSpecifications"]:
        lines+=["",f"深度边界还有 {len(result['frontierSpecifications'])} 条目标规格未展开；可提高追溯层数。"]
    lines+=["","**说明：** 仅展示登记的候选公式及结构依赖；不代表业务确认、实际值可计算或已执行查询。"]
    return "\n".join(lines)

def render_impact(result):
    label=spec_label(result["targetSpecification"]) if result["targetSpecification"] else result["indicatorName"]+"（指标概念范围）"
    lines=[f"**结论：** {label}在 {result['maxDepth']} 层内涉及 {result['potentialAffectedSpecificationCount']} 条潜在公式路径影响规格（去重）。"]
    labels={"REGISTERED_TARGET":"已登记规格依赖","UNBOUND_SPECIFICATION":"规格缺口关联（未建立目标边）","UNRESOLVED_TERM_CANDIDATE":"未解析术语候选（不是已确认依赖）"}
    for kind,rows in result["impactGroups"].items():
        if not rows:continue
        lines+=["",f"### {labels[kind]}"]
        for level in sorted({r["depth"] for r in rows}):
            lines.append(("- 直接关联：" if level==1 else f"- 第{level}层间接关联：")+"；".join(spec_label(r["specification"]) for r in rows if r["depth"]==level)+"。")
    if not result["targetSpecification"]:lines+=["","概念范围会同时检查匹配、缺口及术语候选；三类不互相等同。"]
    else:lines+=["","精确规格范围仅检查已登记目标边；若需排查尚未绑定的规格缺口，请查询指标概念范围。"]
    lines+=["","**说明：** 仅沿登记的候选/辅助表达式和规格边追溯到指定深度；不是已发生的数值影响，也不否定独立文档取数路径。"]
    return "\n".join(lines)

def make_dependency_business_view(result):
    """Project an existing dependency trace to business facts, without retraversal.

    This projection is intentionally not wired to the MCP API in P3.3.1.
    Distinguish registered edges, missing targets, unresolved terms, and inputs.
    Context fields omitted on child nodes are inherited from the root only
    when equal. Preserve expression grouping and operand occurrences.
    """
    root = result["rootSpecification"]
    expanded = result["expandedSpecifications"]
    frontier = result["frontierSpecifications"]
    context_keys = ("businessScenario", "timeGranularity", "organizationScope")

    def compact_spec(spec, depth, is_expanded):
        item = {k: spec[k] for k in ("specificationId", "indicatorName",
                                     "specificationType", "periodType")}
        item.update(depth=depth, expanded=is_expanded)
        for key in context_keys:
            if depth == 0 or spec[key] != root[key]:
                item[key] = spec[key]
        return item

    matched_count = missing_count = unresolved_count = 0
    specs = []
    for ctx in expanded:
        item = compact_spec(ctx["specification"], ctx["depth"], True)
        item.update(valueMethod=ctx["valueMethod"],
                    selectionStatus=ctx["selectionStatus"])
        groups = []
        has_issues = False
        for original in ctx["expressionGroups"]:
            group = {k: original[k] for k in ("expressionId", "role", "purpose",
                                             "formula", "formulaReviewStatus")}
            dependencies, issues = [], []
            for binding in original["bindings"]:
                if binding["targetSpecificationId"] is not None:
                    matched_count += 1
                    dependencies.append({k: binding[k] for k in (
                        "targetSpecificationId", "targetIndicatorName",
                        "matchStatus", "confirmationStatus")})
                else:
                    missing_count += 1
                    issues.append(dict(type=binding["matchStatus"],
                                       targetIndicatorId=binding["targetIndicatorId"],
                                       targetIndicatorName=binding["targetIndicatorName"],
                                       confirmationStatus=binding["confirmationStatus"]))
            for term in original["unresolvedTerms"]:
                unresolved_count += 1
                issue = dict(type="UNRESOLVED_TERM",
                             sourceTerm=term["sourceTerm"],
                             unresolvedReferenceId=term["unresolvedReferenceId"])
                if term.get("candidateIndicatorIds"):
                    issue["candidateIndicatorIds"] = list(term["candidateIndicatorIds"])
                issues.append(issue)
            inputs = [{k: value[k] for k in ("dataInputId", "name", "sourceMapped", "candidateSourceBindings")}
                      for value in original["inputs"]]
            group.update(dependencies=dependencies, issues=issues, inputs=inputs)
            has_issues = has_issues or bool(issues)
            groups.append(group)
        item["formulaGroups"] = groups
        if has_issues or ctx["selectionStatus"] == "UNBOUND":
            item["documentarySourceAvailable"] = ctx["documentarySourceBindingCount"] > 0
        specs.append(item)

    # The existing traversal guarantees all frontier specs are at maxDepth.
    specs.extend(compact_spec(spec, result["maxDepth"], False) for spec in frontier)
    coverage = dict(
        requestedDepth=result["maxDepth"],
        reachedDepth=max((item["depth"] for item in specs), default=0),
        discoveredSpecificationCount=len(specs),
        expandedSpecificationCount=len(expanded),
        unexpandedSpecificationCount=len(frontier),
        matchedOperandCount=matched_count,
        missingOperandCount=missing_count,
        unresolvedTermOccurrenceCount=unresolved_count,
        traversalStatus="DEPTH_LIMIT_REACHED" if frontier else "COMPLETE_REGISTERED_GRAPH",
        issueScope="EXPANDED_SPECIFICATIONS")
    response = dict(schemaVersion="1.0", view="BUSINESS",
                    rootSpecificationId=root["specificationId"],
                    specifications=specs, coverage=coverage,
                    executionStatus=result["executionStatus"])
    if "cycleComponents" in result:
        response["cycleComponents"] = result["cycleComponents"]
    return response


def render_dependency_business_view(view):
    """Render the same compact business facts used by structured output."""
    nodes = view["specifications"]
    coverage = view["coverage"]
    root = next(n for n in nodes if n["specificationId"] == view["rootSpecificationId"])
    lines = [f"**{spec_label(root)}** · {root['specificationId']}"]
    for node in nodes:
        if not node["expanded"]:
            continue
        groups = node["formulaGroups"]
        if node["depth"]:
            lines.append(f"\n### 第{node['depth']}层 · {spec_label(node)} · {node['specificationId']}")
        if node["selectionStatus"] == "UNBOUND":
            lines.append("未登记主公式。")
        elif node["selectionStatus"] == "MULTIPLE":
            lines.append("存在多个主公式候选，未自动选择。")
        for g in groups:
            role = "辅助计算（非实际值）" if g["role"] == "SUPPORTING" else "主公式候选"
            lines.append(f"- {role}：{g['formula']}（{g['formulaReviewStatus']}）")
            for dep in g["dependencies"]:
                status = {"PENDING_BUSINESS_CONFIRMATION":"待业务确认",
                          "CONFIRMED":"已确认","REJECTED":"已拒绝",
                          "SUPERSEDED":"已替代"}.get(dep["confirmationStatus"],dep["confirmationStatus"])
                match = {"UNIQUE_DIMENSION_MATCH":"唯一结构匹配"}.get(dep["matchStatus"],dep["matchStatus"])
                lines.append(f"  - {dep['targetIndicatorName']}：{dep['targetSpecificationId']}（{status}；{match}）")
            for issue in g["issues"]:
                if issue["type"] == "UNRESOLVED_TERM":
                    lines.append(f"  - 术语待确认：{issue['sourceTerm']}（{issue['unresolvedReferenceId']}）")
                else:
                    label = {"NO_COMPATIBLE_SPECIFICATION":"缺少兼容规格",
                             "MULTIPLE_COMPATIBLE_SPECIFICATIONS":"多个兼容规格，尚未选定"}.get(issue["type"],issue["type"])
                    lines.append(f"  - 规格缺口：{issue['targetIndicatorName']}（{label}；{issue['confirmationStatus']}）")
            for item in g["inputs"]:
                label = "来源已映射" if item["sourceMapped"] else "候选来源待确认" if item.get("candidateSourceBindings") else "来源未映射"
                lines.append(f"  - 基础输入：{item['name']}（{label}）")
        if node.get("documentarySourceAvailable"):
            lines.append("另有已登记文档取数路径（未执行）。")
    if view.get("cycleComponents"):
        lines.append("**循环依赖：** " + "；".join("、".join(c) for c in view["cycleComponents"])
                     + "。存在循环，不代表可完成公式计算。")
    lines.append(f"\n**覆盖范围：** 已发现 {coverage['discoveredSpecificationCount']} 个规格（含根），"
                 f"展开 {coverage['expandedSpecificationCount']} 个，边界 {coverage['unexpandedSpecificationCount']} 个未展开。"
                 f"仅已展开范围检查缺口；本次未执行实际计算或取数。")
    return "\n".join(lines)

