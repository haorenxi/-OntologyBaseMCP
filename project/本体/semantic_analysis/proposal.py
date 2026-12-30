"""G3-E5: validate knowledge claims supporting LLM analysis suggestions.

No retrieval strategy reimplementation, calculation, or data query. The caller
must supply a server-owned AnalysisRecord; E7 must not accept arbitrary records
from the MCP client. Replaying recorded G2 requests binds evidence to its content
identity. Free-text title/objective/reason are preserved as suggestions, never
certified as true by structural validation.
"""
from __future__ import annotations

import json

from .models import (AnalysisProposal, AnalysisRecord, ClaimVerification, EntityRef,
                     GraphEvidenceRef, GraphKnowledgeStatus, MappingSource,
                     ValidatedProposal, ValidationCheck, validate_contract)


_COMPUTATION_GAPS = {"MULTIPLE_MAIN_FORMULAS", "NO_MAIN_FORMULA", "NO_COMPATIBLE_SPECIFICATION",
                     "UNRESOLVED_EXPRESSION_REFERENCE", "AMBIGUOUS_SPECIFICATION_MATCH"}


def _key(row):
    return row["entityType"], row["entityId"]


def _json(value):
    # Exact JSON equality avoids Python's True == 1 ambiguity.
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _check(name, status, reason):
    return ValidationCheck(checkType=name, status=status, reason=reason)


class _GraphView:
    def __init__(self, graph):
        self.graph = graph
        self.id = graph["analysisSubgraphId"]
        self.nodes = {_key(n): n for n in graph["nodes"]}
        self.edges = {e["edgeId"]: e for e in graph["edges"]}
        if len(self.nodes) != len(graph["nodes"]) or len(self.edges) != len(graph["edges"]):
            raise ValueError("duplicate evidence identity in G2 graph")

    def status(self):
        return GraphKnowledgeStatus(analysisSubgraphId=self.id, coverage=self.graph["coverage"]["retrievalCoverage"],
                                    knowledgeIntegrity=self.graph["knowledgeIntegrity"],
                                    gapCodes=sorted({g["code"] for g in self.graph["knowledgeGaps"]}),
                                    reviewWarningCodes=sorted({w["code"] for w in self.graph["reviewWarnings"]}))

    def verified_ref(self, node_keys=(), edge_ids=()):
        nodes, edges = set(node_keys), set(edge_ids)
        if not nodes <= self.nodes.keys() or not edges <= self.edges.keys():
            raise ValueError("reference not present in this recorded G2 subgraph")
        for edge_id in edges:
            edge = self.edges[edge_id]
            nodes.update((_key(edge["from"]), _key(edge["to"])))
        if not nodes <= self.nodes.keys():
            raise ValueError("edge endpoint absent from recorded G2 subgraph")
        return GraphEvidenceRef(analysisSubgraphId=self.id,
                                nodeRefs=[EntityRef(entityType=t, entityId=i) for t, i in sorted(nodes)],
                                edgeIds=sorted(edges))

    @staticmethod
    def sources(item):
        return [MappingSource.model_validate(source) for source in item["sources"]]


class AnalysisProposalValidator:
    def __init__(self, retrieval_coordinator):
        self.retrieval = retrieval_coordinator

    def _graph(self, graph_id, decisions, cache):
        from subgraph import TraversalError
        if graph_id not in cache:
            try:
                if graph_id not in decisions:
                    raise ValueError("graph ID is not registered in this analysis record")
                result = self.retrieval.replay(decisions[graph_id])
                cache[graph_id] = (_GraphView(result.subgraph), None)
            except (ValueError, TraversalError) as exc:
                cache[graph_id] = (None, str(exc).strip()[:1500] or "recorded graph cannot be replayed")
        return cache[graph_id]

    def _claim(self, claim, view, error):
        if claim.kind == "BUSINESS_HYPOTHESIS":
            return ClaimVerification(claim=claim, status="HYPOTHESIS", reason="业务假设，不是已登记事实或已证实因果关系")
        if view is None:
            return ClaimVerification(claim=claim, status="INVALID", reason=error or "无法恢复知识子图")
        if claim.kind in ("ENTITY_PRESENT", "PROPERTY_EQUALS"):
            node = view.nodes.get(claim.entity.key())
            if node is None:
                return ClaimVerification(claim=claim, status="UNSUPPORTED", reason="该实体未出现在指定子图；不能推断本体全局不存在")
            ref = view.verified_ref([claim.entity.key()])
            if claim.kind == "ENTITY_PRESENT":
                return ClaimVerification(claim=claim, status="VERIFIED", reason="实体实际存在于被引用子图",
                                         observedValue=claim.entity.model_dump(), evidence=[ref], sources=view.sources(node))
            summary = node["summary"]
            if claim.propertyName not in summary:
                return ClaimVerification(claim=claim, status="UNSUPPORTED", reason="该属性未包含在此子图的节点摘要中，不能补造")
            observed = summary[claim.propertyName]
            if _json(observed) != _json(claim.expectedValue):
                return ClaimVerification(claim=claim, status="INVALID", reason="断言属性值与实际本体字段不一致",
                                         observedValue=observed, evidence=[ref], sources=view.sources(node))
            return ClaimVerification(claim=claim, status="VERIFIED", reason="属性名及值与真实节点摘要一致",
                                     observedValue=observed, evidence=[ref], sources=view.sources(node))
        edge = view.edges.get(claim.edgeId)
        if edge is None:
            return ClaimVerification(claim=claim, status="UNSUPPORTED", reason="指定关系边未出现在该子图，不能建立此关联")
        ref = view.verified_ref(edge_ids=[claim.edgeId])
        observed = {"relationType": edge["relationType"], "from": edge["from"], "to": edge["to"], "attributes": edge["attributes"]}
        if (edge["relationType"] != claim.relationType or _key(edge["from"]) != claim.fromEntity.key()
                or _key(edge["to"]) != claim.toEntity.key()):
            return ClaimVerification(claim=claim, status="INVALID", reason="关系类型、规范方向或端点与真实关系边不一致",
                                     observedValue=observed, evidence=[ref], sources=view.sources(edge))
        if any(k not in edge["attributes"] or _json(edge["attributes"][k]) != _json(v) for k, v in claim.expectedAttributes.items()):
            return ClaimVerification(claim=claim, status="INVALID", reason="断言关系属性与真实登记属性不一致",
                                     observedValue=observed, evidence=[ref], sources=view.sources(edge))
        return ClaimVerification(claim=claim, status="VERIFIED", reason="已核对真实关系边的类型、端点方向及声明的属性",
                                 observedValue=observed, evidence=[ref], sources=view.sources(edge))

    @staticmethod
    def _merge_refs(refs, views):
        groups = {}
        for ref in refs:
            nodes, edges = groups.setdefault(ref.analysisSubgraphId, (set(), set()))
            nodes.update(n.key() for n in ref.nodeRefs)
            edges.update(ref.edgeIds)
        return [views[g].verified_ref(nodes, edges) for g, (nodes, edges) in sorted(groups.items())]

    @staticmethod
    def _direction(proposal, claims, graph_statuses):
        """Check minimum evidence for the requested direction, not graph traversal.

        Only verified *structured* facts qualify; presence alone is insufficient
        to justify a recommendation. No calculated contribution, comparison
        eligibility or causal conclusion is asserted by this gate.
        """
        verified = [x for x in claims if x.status == "VERIFIED"]
        substantive = [x for x in verified if x.claim.kind != "ENTITY_PRESENT"]
        targets = {t.key() for t in proposal.targets}
        # Only facts directly about a target or its declared relationship count.
        relevant = set()
        for x in substantive:
            c = x.claim
            if c.kind == "PROPERTY_EQUALS":
                relevant.add(c.entity.key())
            elif c.kind == "RELATION_PRESENT":
                relevant.update((c.fromEntity.key(), c.toEntity.key()))
        if not substantive:
            return "FAIL", "只确认实体存在或没有已验证结构化知识，尚不足以支持分析推荐"
        if not targets <= relevant:
            return "NEEDS_CONFIRMATION", "至少一个分析对象缺少直接关联的属性或关系证据"
        if proposal.directionType is None:
            return "NEEDS_CONFIRMATION", "分析方向类型未明确"
        if proposal.directionType == "CROSS_DOMAIN_EXPLORATION":
            domains={t for t in targets if t[0]=="BusinessDomain"}
            if len(domains)<2:
                return "NEEDS_CONFIRMATION", "跨领域探索至少需要两个明确领域目标"
            bridges={}
            for x in substantive:
                c=x.claim
                if c.kind=="RELATION_PRESENT" and c.relationType=="BELONGS_TO" and c.fromEntity.entityType=="IndicatorConcept" and c.toEntity.key() in domains:
                    bridges.setdefault(c.fromEntity.key(),set()).add(c.toEntity.key())
            if not any(domains<=d for d in bridges.values()):
                return "NEEDS_CONFIRMATION", "需要同一指标到所选领域的真实归属边；同现不等于关系"
            return "PASS", "存在已核验的共享指标及跨领域归属，仅支持并列观察与分析线索，不证明计算或因果"
        if proposal.directionType == "DECOMPOSITION":
            if any(t[0] != "IndicatorSpecification" for t in targets):
                return "NEEDS_CONFIRMATION", "构成分解需要定位具体指标规格"
            main = {x.claim.fromEntity.key() for x in substantive
                    if x.claim.kind == "RELATION_PRESENT" and x.claim.relationType == "USES_EXPRESSION"
                    and x.observedValue["attributes"].get("role") == "MAIN"}
            if not targets <= main:
                return "NEEDS_CONFIRMATION", "每个构成分解目标都需要已登记MAIN主公式证据，辅助表达式不满足条件"
            if any(set(g.gapCodes) & {"MULTIPLE_MAIN_FORMULAS","NO_MAIN_FORMULA"} for g in graph_statuses):
                return "NEEDS_CONFIRMATION", "主公式不唯一或缺失，不能选择唯一分解路径"
            if any(g.coverage != "COMPLETE" or set(g.gapCodes) & _COMPUTATION_GAPS for g in graph_statuses):
                return "PASS", "已核验登记主公式，可按当前项目知识解释局部构成；未证明计算闭合，缺口仍由执行子图检查"
        elif proposal.directionType == "COMPARISON":
            return "NEEDS_CONFIRMATION", "比较方向有候选知识依据，但期间、机构、统计口径及可比性仍需G4/G5确认"
        elif proposal.directionType == "RULE_INTERPRETATION":
            if not any(t == "BusinessRule" for t, _ in relevant):
                return "NEEDS_CONFIRMATION", "规则解析需要真实业务规则的属性或关系证据"
        elif proposal.directionType == "PROVENANCE":
            # A verified property / relation has mapping provenance. This is
            # knowledge provenance only, never proof of actual data retrieval.
            return "PASS", "存在可核对的知识来源证据；实际取数证据尚未生成"
        return "PASS", "候选方向具备最低限度的已核验本体知识依据；非执行许可或业务结论"

    def _validate_one(self, proposal, record, decisions, cache):
        views, hint_refs, hint_errors = {}, [], []
        for hint in proposal.evidenceHints:
            view, error = self._graph(hint.analysisSubgraphId, decisions, cache)
            if view is None:
                hint_errors.append(error)
                continue
            views[view.id] = view
            try:
                hint_refs.append(view.verified_ref([n.key() for n in hint.nodeRefs], hint.edgeIds))
            except ValueError as exc:
                hint_errors.append(str(exc))
        claims = []
        for claim in proposal.knowledgeClaims:
            if claim.kind == "BUSINESS_HYPOTHESIS":
                claims.append(self._claim(claim, None, None))
            else:
                view, error = self._graph(claim.analysisSubgraphId, decisions, cache)
                if view is not None:
                    views[view.id] = view
                claims.append(self._claim(claim, view, error))
        # A mismatched claim can report counter-evidence in its own verification;
        # do not promote counter-evidence into the proposal's supporting refs.
        refs = self._merge_refs([*hint_refs, *(ref for c in claims if c.status == "VERIFIED" for ref in c.evidence)], views)
        graph_statuses = [view.status() for _, view in sorted(views.items())]
        target_nodes = {n.key() for ref in refs for n in ref.nodeRefs}
        target_complete = {t.key() for t in proposal.targets} <= target_nodes
        direction_status, direction_reason = self._direction(proposal, claims, graph_statuses)
        target_keys = {t.key() for t in proposal.targets}
        combined_alternatives = any(
            m.matchStatus == "AMBIGUOUS" and len(target_keys & {c.entity.key() for c in m.candidates if c.decision == "RETAIN"}) > 1
            for m in record.matches
        )
        if combined_alternatives and direction_status == "PASS":
            direction_status, direction_reason = "NEEDS_CONFIRMATION", "同一用户术语的多个歧义候选被纳入一个建议；需要区分并行观察与最终选择"
        checks = [
            _check("EVIDENCE_HINTS", "FAIL" if hint_errors else "PASS", "；".join(hint_errors)[:2048] if hint_errors else "已检查提供的子图引用，未发现失配"),
            _check("TARGET_REFERENCE", "PASS" if target_complete else "NEEDS_CONFIRMATION", "目标具有实际图节点引用" if target_complete else "部分目标未绑定真实图节点"),
            _check("KNOWLEDGE_CLAIMS", "FAIL" if any(c.status == "INVALID" for c in claims) else "PASS" if claims and all(c.status == "VERIFIED" for c in claims) else "NEEDS_CONFIRMATION", "结构化事实断言逐项校验；假设及不完整知识保持独立状态"),
            _check("DIRECTION_APPLICABILITY", direction_status, direction_reason),
        ]
        limitations = ["标题、分析目的及LLM推荐理由仍是建议文字；已校验的仅为结构化本体事实及候选方向的最低适用条件。",
                       "未进行用户确认、事实查询、规则执行或指标计算；不授予执行权限。"]
        for g in graph_statuses:
            if g.coverage == "TRUNCATED":
                limitations.append(f"{g.analysisSubgraphId}：G2召回被截断，不代表完整知识范围。")
            if g.gapCodes:
                limitations.append(f"{g.analysisSubgraphId}：召回知识缺口 {','.join(g.gapCodes)}。")
            if g.reviewWarningCodes:
                limitations.append(f"{g.analysisSubgraphId}：业务或公式审核提示 {','.join(g.reviewWarningCodes)}。")
        if any(c.status == "HYPOTHESIS" for c in claims):
            limitations.append("业务假设须另行验证，不视为本体事实或已证实因果关系。")
        if proposal.directionType == "PROVENANCE":
            limitations.append("文档取数绑定及本体来源不是运行时真实取数证据。")
        if hint_errors or any(c.status == "INVALID" for c in claims):
            state, reason = "INVALID", "图引用或事实断言与真实知识不一致，不能推荐为已支持路径"
        elif not any(c.status == "VERIFIED" for c in claims):
            state, reason = "UNSUPPORTED", "尚无已验证结构化知识事实支持该分析方向"
        elif all(c.status == "PASS" for c in checks):
            state, reason = "SUPPORTED", "分析方向的结构化知识依据已核验，可开展知识分析；数值执行需独立校验"
        else:
            state, reason = "NEEDS_CLARIFICATION", "存在部分真实知识依据，但仍有方向、条件或证据缺口"
        return ValidatedProposal(proposal=proposal, evidenceStatus=state, verifiedEvidence=refs,
                                 validationChecks=checks, decisionReason=reason, limitations=limitations,
                                 claimVerifications=claims, graphStatuses=graph_statuses)

    def validate(self, record: AnalysisRecord | dict, proposals: list[AnalysisProposal | dict]) -> list[ValidatedProposal]:
        record = validate_contract(AnalysisRecord, record)
        if not isinstance(proposals, list) or len(proposals) > 50:
            raise ValueError("proposal request must be a list of at most 50 proposals")
        items = [validate_contract(AnalysisProposal, p) for p in proposals]
        if len({p.proposalId for p in items}) != len(items):
            raise ValueError("duplicate proposal ID")
        decisions = {r.analysisSubgraphId: r for r in record.retrievals if r.analysisSubgraphId is not None}
        cache = {}
        return [self._validate_one(p, record, decisions, cache) for p in items]
