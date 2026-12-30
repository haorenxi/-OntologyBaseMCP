"""G3-E4: deterministic request coordination for the *existing* G2 service.

No ontology edges, traversal directions, SQL, execution or data-provider access
are implemented here. Each alternative seed has an independent graph; identical
seeds are deduplicated without losing their original mention references.
"""
from __future__ import annotations

from hashlib import sha256
import json

from .intent import IntentService
from .models import (AnalysisIntent, MatchSuggestion, RetrievedKnowledge, RetrievalDecision,
                     RetrievalFailure, SemanticRetrievalBatch, validate_contract)
from .resolution import ResolutionService


_PROFILE_ORDER = ("DISCOVERY", "SEMANTIC", "COMPUTATION", "PROVENANCE")
_INTENT_PROFILES = {
    "KNOWLEDGE_EXPLORATION": ("DISCOVERY", "SEMANTIC"),
    "BUSINESS_ANALYSIS": ("DISCOVERY", "SEMANTIC"),
    "SEMANTIC_EXPLANATION": ("SEMANTIC",),
    "FACT_QUERY": ("DISCOVERY",),
}
_NEED_PROFILES = {
    "INDICATOR_DISCOVERY": "DISCOVERY",
    "BUSINESS_MEANING": "SEMANTIC",
    "CALCULATION_LOGIC": "COMPUTATION",
    "DATA_PROVENANCE": "PROVENANCE",
}


class RetrievalCoordinator:
    DEFAULT_BATCH_LIMIT = 6
    MAX_BATCH_LIMIT = 16

    def __init__(self, ontology, resolution_service: ResolutionService | None = None, *, request_model=None):
        from subgraph import AnalysisSubgraphService, TraversalError

        self.ontology = ontology
        self.resolution_service = resolution_service or ResolutionService(ontology)
        if self.resolution_service.matching.ontology is not ontology:
            raise ValueError("G3-E3 and G2 retrieval must share the same ontology snapshot")
        self.intent_service = IntentService()
        self.g2 = AnalysisSubgraphService(ontology)
        self._traversal_error = TraversalError
        # Existing G2 transport schema is the only authority. Injection avoids a
        # circular import when E7 registers this service in performance_mcp.py.
        if request_model is None:
            from performance_mcp import AnalysisSubgraphRequest
            request_model = AnalysisSubgraphRequest
        self.request_model = request_model
        self.limits_model = request_model.model_fields["traversalLimits"].annotation

    def _profiles(self, intent):
        reasons = {p: [] for p in _PROFILE_ORDER}
        for intent_type in intent.intentTypes:
            for profile in _INTENT_PROFILES.get(intent_type, ()):
                reasons[profile].append(f"意图:{intent_type}")
        needs = [n for n in intent.knowledgeNeeds if n.origin != "UNRESOLVED"]
        for need in needs:
            profile = _NEED_PROFILES.get(need.needType)
            if profile:
                marker = f"知识需求:{need.needType}({need.origin})"
                if marker not in reasons[profile]:
                    reasons[profile].append(marker)
        # A decision-only trace is served by the evidence layer, not the graph.
        # A general trace with no more precise knowledge type requests provenance.
        if "TRACEABILITY" in intent.intentTypes and not needs:
            reasons["PROVENANCE"].append("未细分的回溯意图:先获取已登记来源知识")
        selected = [p for p in _PROFILE_ORDER if reasons[p]]
        reason = "；".join(f"{p}<-{','.join(reasons[p])}" for p in selected)
        return selected, reason

    def _intent_label(self, intent):
        # Compact structural description; the original question and semantic
        # anchors are retained by E1/E3, not stuffed into G2's length-limited label.
        needs = sorted({n.needType for n in intent.knowledgeNeeds if n.origin != "UNRESOLVED"})
        return ";".join([*intent.intentTypes, *needs])

    def _groups(self, resolution):
        groups = {}
        for match in resolution.matches:
            if match.matchStatus in ("CONFLICT", "UNMATCHED"):
                continue
            for candidate in match.candidates:
                if candidate.decision != "RETAIN":
                    continue
                key = candidate.entity.key()
                if key not in groups:
                    groups[key] = {"seed": candidate.entity.model_dump(), "mentions": [], "statuses": []}
                group = groups[key]
                if match.mentionId not in group["mentions"]:
                    group["mentions"].append(match.mentionId)
                    group["statuses"].append(match.matchStatus)
        # Do not combine different candidates, even if multiple matches are
        # ambiguous alternatives. One exact seed can serve several mentions.
        return list(groups.values())

    def _request(self, group, intent, profiles, limits):
        seed = group["seed"]
        # G2 treats explicit domain scope roots as expansion permission. For a
        # precise indicator/spec/rule, never turn implicit membership into an
        # explicit domain root. If the user independently mentioned a domain,
        # its own separate eligible candidate can be retrieved as another graph.
        primary = [seed["entityId"]] if seed["entityType"] == "BusinessDomain" else []
        return self.request_model.model_validate({
            "seedNodes": [seed], "profiles": profiles,
            "domainScope": {"primaryDomainIds": primary, "secondaryDomainIds": [],
                            "includeSecondaryMemberships": True, "allowCrossDomain": True},
            "traversalLimits": limits.model_dump(mode="json"),
            "analysisIntent": self._intent_label(intent), "detail": "full",
        })

    def _decision(self, group, intent_fingerprint, request, profile_reason, limits_supplied):
        raw = request.model_dump(mode="json")
        identity = {"intentFingerprint": intent_fingerprint, "mentionIds": group["mentions"], "request": raw}
        retrieval_id = "retrieval:" + sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                                         separators=(",", ":")).encode("utf-8")).hexdigest()
        domain_reason = ("独立候选业务领域作为检索根，不表示最终用户选择；主次归属及跨域扩展由G2控制。"
                         if group["seed"]["entityType"] == "BusinessDomain"
                         else "具体指标/规格/规则直接作为种子；不把隐式领域归属升级为显式扩展根；G2保留原有受控跨域规则。")
        return RetrievalDecision(retrievalId=retrieval_id, mentionIds=group["mentions"], request=raw,
                                 parameterReasons={
                                     "seedNodes": f"E3保留的真实候选 {group['seed']['entityType']}/{group['seed']['entityId']}；"
                                                  f"匹配状态={','.join(group['statuses'])}；相同种子复用，不合并不同候选。",
                                     "profiles": profile_reason,
                                     "domainScope": domain_reason,
                                     "traversalLimits": "调用方显式限制，经G2现有协议校验。" if limits_supplied else "使用G2现有默认边界，保留截断状态，不自动放宽。",
                                     "analysisIntent": "由结构化意图类型及知识需求生成紧凑标识；原始问题保留在意图记录。",
                                     "detail": "内部保留完整G2证据；传输摘要由后续MCP服务处理。",
                                 })

    def _run_g2(self, request):
        from subgraph import DomainScope, SeedNode

        scope, limits = request.domainScope, request.traversalLimits
        # Same delegation as the existing PerformanceService; no edge policies
        # or relation traversal implementation here.
        return self.g2.retrieve_analysis_subgraph(
            [SeedNode(s.entityType, s.entityId) for s in request.seedNodes],
            profiles=request.profiles,
            domain_scope=DomainScope(tuple(scope.primaryDomainIds), tuple(scope.secondaryDomainIds),
                                     scope.includeSecondaryMemberships, scope.allowCrossDomain),
            analysis_intent=request.analysisIntent, max_depth=limits.maxDepth,
            max_nodes=limits.maxNodes, max_edges=limits.maxEdges,
        )

    def replay(self, decision: RetrievalDecision | dict) -> RetrievedKnowledge:
        """For server-owned evidence records only, not an MCP arbitrary request.

        E5/E6 use this to rehydrate a graph and verify its content identity. A
        different graph/version must be re-retrieved and the proposal rechecked.
        """
        decision = validate_contract(RetrievalDecision, decision)
        if decision.analysisSubgraphId is None:
            raise ValueError("cannot replay a decision without a recorded graph ID")
        req = self.request_model.model_validate(decision.request)
        graph = self._run_g2(req)
        return RetrievedKnowledge(decision=decision, subgraph=graph)

    def retrieve(self, intent: AnalysisIntent | dict, suggestions: list[MatchSuggestion | dict] | None = None,
                 *, reviewed_mention_ids: list[str] | None = None, offset: int = 0,
                 limit: int = DEFAULT_BATCH_LIMIT, traversal_limits: dict | None = None,
                 retrieval_stage="LEGACY_FULL", focus_seeds=(), focus_needs=()) -> SemanticRetrievalBatch:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= self.MAX_BATCH_LIMIT:
            raise ValueError("retrieval offset must be nonnegative and limit must be 1..16")
        limits = self.limits_model.model_validate({} if traversal_limits is None else traversal_limits)
        prepared = self.intent_service.prepare(intent)
        intent = prepared.intent
        # Do not accept caller-authored validated match records. Re-run E3 on
        # inputs against the actual ontology, including rejected suggestions.
        resolution = self.resolution_service.resolve(intent, suggestions, reviewed_mention_ids=reviewed_mention_ids)
        profiles, profile_reason = self._profiles(intent)
        if retrieval_stage == "EXPLORE":
            profiles = [p for p in profiles if p in ("DISCOVERY", "SEMANTIC")]
            if not profiles and any(p in self._profiles(intent)[0] for p in ("COMPUTATION", "PROVENANCE")):
                profiles = ["SEMANTIC"]
            profile_reason = "探索阶段仅召回业务语义及发现知识；计算和来源按明确分析范围延后扩展。"
        elif retrieval_stage == "FOCUSED":
            if not focus_seeds or not focus_needs or any(n not in _NEED_PROFILES for n in focus_needs):
                raise ValueError("FOCUSED requires retained seeds and explicit supported knowledge needs")
            profiles = [p for p in _PROFILE_ORDER if p in {_NEED_PROFILES[n] for n in focus_needs}]
            profile_reason = "定向阶段按明确知识需求召回：" + ",".join(focus_needs)
        elif retrieval_stage != "LEGACY_FULL":
            raise ValueError("unknown retrieval stage")
        groups = self._groups(resolution) if profiles else []
        if retrieval_stage == "EXPLORE" and set(intent.intentTypes) & {"BUSINESS_ANALYSIS", "KNOWLEDGE_EXPLORATION"}:
            groups.sort(key=lambda g: g["seed"]["entityType"] != "BusinessDomain")
        elif retrieval_stage == "FOCUSED":
            keys = {(s.entityType, s.entityId) for s in focus_seeds}
            available = {(g["seed"]["entityType"], g["seed"]["entityId"]) for g in groups}
            if not keys <= available:
                raise ValueError("focused seed must be an E3 retained candidate; do not invent or bypass semantic matching")
            groups = [g for g in groups if (g["seed"]["entityType"], g["seed"]["entityId"]) in keys]
        total = len(groups)
        if offset > total:
            raise ValueError("retrieval offset exceeds eligible candidate requests")
        if not groups:
            status = "NOT_REQUIRED" if not profiles else "BLOCKED"
            reason = ("本次为已有分析决策证据需求；不需要扩展G2知识子图。" if not profiles
                      else "没有可检索的已保留实体；待审核、知识缺口或口径冲突仍保留在匹配记录中。")
            return SemanticRetrievalBatch(resolution=resolution, requestTotal=0, offset=offset, limit=limit,
                                          status=status, reason=reason)
        end = min(offset + limit, total)
        retrieved, failures = [], []
        for group in groups[offset:end]:
            req = self._request(group, intent, profiles, limits)
            decision = self._decision(group, prepared.intentFingerprint, req, profile_reason, traversal_limits is not None)
            try:
                graph = self._run_g2(req)
            except self._traversal_error as error:
                reason = str(error).strip()[:2048] or "G2 检索失败"
                failures.append(RetrievalFailure(decision=decision, code="G2_TRAVERSAL_ERROR", reason=reason))
                continue
            # Set linked fields atomically; do not claim a graph if G2 failed.
            completed = RetrievalDecision.model_validate(dict(decision.model_dump(),
                analysisSubgraphId=graph["analysisSubgraphId"], coverage=graph["coverage"]["retrievalCoverage"]))
            retrieved.append(RetrievedKnowledge(decision=completed, subgraph=graph))
        next_offset = end if end < total else None
        incomplete = bool(offset or next_offset is not None or failures or resolution.pendingReviews
                          or any(m.matchStatus in ("UNMATCHED", "CONFLICT") for m in resolution.matches)
                          or any(r.decision.coverage != "COMPLETE" for r in retrieved))
        return SemanticRetrievalBatch(resolution=resolution, retrieved=retrieved, failures=failures,
                                      requestTotal=total, offset=offset, limit=limit, nextOffset=next_offset,
                                      status="PARTIAL" if incomplete else "COMPLETE",
                                      reason="存在分页、知识检索截断、待审核、冲突或检索失败；保留实际边界。" if incomplete
                                      else "所有计划候选知识检索均已完成；不代表语义已确认、计算闭合或数据可用。")
