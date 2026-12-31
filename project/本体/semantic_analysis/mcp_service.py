"""G3-E7: two business-facing tools, no execution authorization or fact access."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import RLock
from typing import Annotated, Literal

from pydantic import Field, JsonValue, TypeAdapter

from .entity_matching import EntityMatchingService
from .evidence import DecisionTraceService, EvidenceError, SQLiteDecisionEvidenceStore, new_analysis_id
from .intent import IntentService
from .models import (AnalysisIntent, AnalysisProposal, AnalysisRecord, Contract, EdgeId, EntityRef,
                     GraphId, Identifier, MatchSuggestion, RetrievedKnowledge, RetrievalProgress, SeedRef, ReasonText, KnowledgeNeedType, ShortText, ProposalDirection, PropertyClaim, HypothesisClaim)
from .proposal import AnalysisProposalValidator
from .resolution import ResolutionService
from .retrieval import RetrievalCoordinator
from .plan import PlanCreateRequest, PlanRevisionRequest, PlanValidateRequest, PlanTraceRequest, PlanService

from .execution import ExecutionTraceRequest, ExecutionTraceService
from .conclusion import ConclusionRecordRequest, ConclusionTraceRequest, ConclusionFindRequest, ConclusionService
from .open_semantics import (SemanticCuesRequest, RelationOverviewRequest, semantic_cues, relation_overview,
                             BusinessContextRequest, business_context)

EVIDENCE_PATH_ENV = 'G3_EVIDENCE_DB'
MAX_RESPONSE_BYTES = 512 * 1024
MAX_RETRIEVALS = 50


class DiscoverRequest(Contract):
    action: Literal['DISCOVER']
    intent: AnalysisIntent


class PrepareContextRequest(Contract):
    """I8.2.1: one bounded, candidate-only G3 discovery + G2 exploration."""
    action: Literal['PREPARE_CONTEXT']
    intent: AnalysisIntent


class RevisionRequest(Contract):
    analysisId: Identifier
    expectedRevision: int = Field(ge=1)


class CatalogRequest(RevisionRequest):
    action: Literal['CATALOG_PAGE']
    mentionId: Identifier
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=8, ge=1, le=50)


class RetrieveRequest(RevisionRequest):
    action: Literal['RETRIEVE']
    suggestions: list[MatchSuggestion] | None = Field(default=None, max_length=300)
    reviewedMentionIds: list[Identifier] | None = Field(default=None, max_length=50)
    traversalLimits: dict[str, JsonValue] | None = None
    limit: int = Field(default=1, ge=1, le=16)
    retrievalStage: Literal['EXPLORE', 'FOCUSED'] = 'EXPLORE'
    focusSeeds: list[SeedRef] = Field(default_factory=list, max_length=10)
    focusNeeds: list[KnowledgeNeedType] = Field(default_factory=list, max_length=5)
    scopeReason: ReasonText | None = None


class NextPageRequest(RevisionRequest):
    action: Literal['NEXT_RETRIEVAL_PAGE']
    limit: int = Field(default=1, ge=1, le=16)


class ValidateRequest(RevisionRequest):
    action: Literal['VALIDATE_PROPOSALS']
    proposals: list[AnalysisProposal] = Field(min_length=1, max_length=50)


class CompactEdgeClaim(Contract):
    claimId: Identifier
    analysisSubgraphId: GraphId
    edgeId: EdgeId
    expectedRelationType: Identifier | None = None
    expectedFrom: EntityRef | None = None
    expectedTo: EntityRef | None = None
    expectedAttributes: dict[ShortText, JsonValue] = Field(default_factory=dict, max_length=30)


class CompactDirection(Contract):
    proposalId: Identifier
    title: ShortText
    objective: ReasonText
    targets: list[SeedRef] = Field(min_length=1, max_length=100)
    proposedReason: ReasonText
    directionType: ProposalDirection
    edgeClaims: list[CompactEdgeClaim] = Field(default_factory=list, max_length=50)
    propertyClaims: list[PropertyClaim] = Field(default_factory=list, max_length=50)
    hypotheses: list[HypothesisClaim] = Field(default_factory=list, max_length=50)


class ValidateDirectionsRequest(RevisionRequest):
    """Resolve archived edge references; reuse G3 structured claim validation."""
    action: Literal['VALIDATE_DIRECTIONS']
    directions: list[CompactDirection] = Field(min_length=1, max_length=10)


def _expand_directions(store, record, request):
    registered = {r.analysisSubgraphId for r in record.retrievals}
    cache = {}
    proposals = []
    for d in request.directions:
        claims = [_dump(c) for c in d.propertyClaims] + [_dump(c) for c in d.hypotheses]
        if not 1 <= len(claims) + len(d.edgeClaims) <= 50:
            raise EvidenceError('Each direction must contain 1 to 50 claims')
        for ref in d.edgeClaims:
            gid = ref.analysisSubgraphId
            if gid not in registered:
                raise EvidenceError('Graph is not part of this analysis revision: ' + ref.claimId)
            if gid not in cache:
                graph = store.load_graph(record.analysisId, record.revision, gid)
                cache[gid] = {e['edgeId']: e for e in graph['edges']}
            edge = cache[gid].get(ref.edgeId)
            if edge is None:
                raise EvidenceError('Edge is not part of the archived graph: ' + ref.claimId)
            endpoint = lambda key: {k: edge[key][k] for k in ('entityType', 'entityId')}
            claims.append(dict(claimId=ref.claimId, kind='RELATION_PRESENT', analysisSubgraphId=gid,
                               edgeId=ref.edgeId, relationType=ref.expectedRelationType or edge['relationType'],
                               fromEntity=_dump(ref.expectedFrom) if ref.expectedFrom else endpoint('from'),
                               toEntity=_dump(ref.expectedTo) if ref.expectedTo else endpoint('to'),
                               expectedAttributes=ref.expectedAttributes))
        proposals.append(AnalysisProposal.model_validate(dict(d.model_dump(mode='json', exclude={'edgeClaims','propertyClaims','hypotheses'}), knowledgeClaims=claims)))
    return ValidateRequest(action='VALIDATE_PROPOSALS', analysisId=request.analysisId,
                           expectedRevision=request.expectedRevision, proposals=proposals)


PreparationRequest = Annotated[PrepareContextRequest | DiscoverRequest | CatalogRequest | RetrieveRequest | NextPageRequest | ValidateRequest | ValidateDirectionsRequest |
                               PlanCreateRequest | PlanRevisionRequest | PlanValidateRequest | ConclusionRecordRequest | SemanticCuesRequest,
                               Field(discriminator='action')]


class TraceBase(Contract):
    analysisId: Identifier
    revision: int | None = Field(default=None, ge=1)


class TraceRecordRequest(TraceBase):
    action: Literal['RECORD']
    section: Literal['summary', 'intent', 'discoveryResults', 'matches', 'pendingMatchReviews', 'retrievals',
                     'retrievalFailures', 'retrievalProgress', 'proposals'] = 'summary'
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=5, ge=1, le=50)
    detail: Literal['summary', 'full'] = 'summary'


class TraceHistoryRequest(TraceBase):
    action: Literal['HISTORY']
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)


class TraceGraphRequest(TraceBase):
    action: Literal['GRAPH_PAGE']
    graphId: GraphId
    section: Literal['nodes', 'edges', 'recallEvidence', 'knowledgeGaps', 'reviewWarnings',
                     'crossDomainReferences', 'scopeWarnings', 'coverage', 'metadata'] = 'nodes'
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=50)
    detail: Literal['summary', 'full'] = 'summary'


class TraceObjectRequest(TraceBase):
    action: Literal['OBJECT']
    graphId: GraphId
    entity: EntityRef | None = None
    edgeId: EdgeId | None = None


TraceRequest = Annotated[TraceRecordRequest | TraceHistoryRequest | TraceGraphRequest | TraceObjectRequest | PlanTraceRequest | ExecutionTraceRequest | ConclusionTraceRequest | ConclusionFindRequest | RelationOverviewRequest | BusinessContextRequest,
                         Field(discriminator='action')]


def _dump(model):
    return model.model_dump(mode='json')


def _page(items, offset, limit):
    if offset > len(items):
        raise EvidenceError('分页偏移超过实际记录数量')
    end = min(offset + limit, len(items))
    return {'items': items[offset:end], 'total': len(items), 'offset': offset,
            'nextOffset': end if end < len(items) else None}


def _bounded(result):
    if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode('utf-8')) > MAX_RESPONSE_BYTES:
        raise EvidenceError('响应超过大小上限；使用更小分页或缩小分析范围，不静默截断证据')
    return result


def _proposal_summary(p):
    direction = next((c for c in p.validationChecks if c.checkType == 'DIRECTION_APPLICABILITY'), None)
    facts = [c for c in p.claimVerifications if c.claim.kind != 'BUSINESS_HYPOTHESIS']
    hypotheses = [c for c in p.claimVerifications if c.claim.kind == 'BUSINESS_HYPOTHESIS']
    passed = direction is not None and direction.status == 'PASS'
    if p.evidenceStatus == 'INVALID':
        business_status = 'CONTRADICTED'
    elif p.evidenceStatus == 'SUPPORTED' and passed:
        business_status = 'KNOWLEDGE_READY'
    elif facts and hypotheses and all(c.status == 'VERIFIED' for c in facts) and passed:
        business_status = 'HYPOTHESIS_WITH_KNOWLEDGE_BASIS'
    else:
        business_status = 'INSUFFICIENT_EVIDENCE'
    return {'proposalId': p.proposal.proposalId, 'title': p.proposal.title, 'evidenceStatus': p.evidenceStatus,
            'businessDirectionStatus': business_status,
            'verifiedFactCount': sum(c.status == 'VERIFIED' for c in facts),
            'hypotheses': [{'claimId': c.claim.claimId, 'hypothesis': c.claim.hypothesis, 'status': c.status} for c in hypotheses],
            'freeTextVerified': False,
            'confirmationStatus': p.confirmationStatus, 'decisionReason': p.decisionReason,
            'directionApplicability': _dump(direction) if direction else None,
            'recommendationEligible': p.evidenceStatus == 'SUPPORTED' and direction is not None and direction.status == 'PASS',
            'claimStatuses': [{'claimId': c.claim.claimId, 'kind': c.claim.kind, 'status': c.status,
                               'reason': c.reason} for c in p.claimVerifications],
            'evidenceRefs': [_dump(e) for e in p.verifiedEvidence]}


def _node_summary(n):
    summary = n['summary']
    # Exact registered labels/values only. Full fields and sources stay in the snapshot.
    fields = {k: v for k, v in summary.items() if k.lower().endswith('name') or k in
              ('status', 'domainDefinition', 'specificationType', 'periodType', 'businessScenario', 'timeGranularity')}
    return {'entityType': n['entityType'], 'entityId': n['entityId'], 'isSeed': n.get('isSeed'),
            'nodeRole': n.get('nodeRole'), 'summary': fields, 'sourceCount': len(n.get('sources', []))}


def _edge_summary(e):
    return {k: e[k] for k in ('edgeId', 'relationType', 'from', 'to', 'attributes')}


def _discovery_summary(d):
    return {'mentionId': d.mentionId, 'originalMention': d.originalMention, 'discoveryStatus': d.discoveryStatus,
            'lexicalTotal': d.lexicalTotal, 'lexicalCandidatesPreview': [{'entity': _dump(c.entity), 'entityName': c.entityName,
            'matchType': c.matchType, 'matchedField': c.matchedField, 'matchedText': c.matchedText} for c in d.lexicalCandidates[:5]],
            'previewCount': min(len(d.lexicalCandidates), 5), 'catalogTotal': d.catalog.total if d.catalog else None,
            'catalogNextOffset': d.catalog.nextOffset if d.catalog else None, 'decisionReason': d.decisionReason}


def _match_summary(m):
    return {'mentionId': m.mentionId, 'matchStatus': m.matchStatus, 'decisionReason': m.decisionReason,
            'retainedCount': sum(c.decision == 'RETAIN' for c in m.candidates),
            'candidatesPreview': [{'entity': _dump(c.entity), 'entityName': c.entityName, 'decision': c.decision,
                                   'matchType': c.matchType, 'decisionReason': c.decisionReason} for c in m.candidates[:8]],
            'candidateCount': len(m.candidates), 'unresolvedItems': m.unresolvedItems,
            'suggestionDecisions': [{'entity': _dump(d.suggestion.target), 'decision': d.decision, 'code': d.code,
                                     'reason': d.reason} for d in m.suggestionDecisions[:8]],
            'suggestionDecisionCount': len(m.suggestionDecisions)}


def _graph_preview(item):
    g = item.subgraph
    nodes = sorted(g['nodes'], key=lambda n: (not n.get('isSeed'), n['entityType'] != 'IndicatorConcept', n.get('depth', 0)))
    keys = {(n['entityType'], n['entityId']) for n in nodes[:10]}
    edges = [e for e in g['edges'] if all((e[k]['entityType'], e[k]['entityId']) in keys for k in ('from', 'to'))]
    return {'analysisSubgraphId': item.decision.analysisSubgraphId, 'nodeCount': len(g['nodes']), 'edgeCount': len(g['edges']),
            'knowledgeIntegrity': g['knowledgeIntegrity'], 'coverage': item.decision.coverage, 'profiles': g['profiles'],
            'gapCodes': sorted({x['code'] for x in g['knowledgeGaps']}),
            'reviewWarningCodes': sorted({x['code'] for x in g['reviewWarnings']}),
            'nodesPreview': [_node_summary(n) for n in nodes[:10]], 'edgesPreview': [_edge_summary(e) for e in edges[:8]],
            'previewOnly': True}


def _summary(record):
    progress = record.retrievalProgress
    return {'analysisId': record.analysisId, 'revision': record.revision,
            'discoveryCount': len(record.discoveryResults), 'matchCount': len(record.matches),
            'pendingMatchCount': len(record.pendingMatchReviews), 'retrievalCount': len(record.retrievals),
            'retrievals': [{'retrievalId': r.retrievalId, 'analysisSubgraphId': r.analysisSubgraphId,
                            'seedNodes': r.request.get('seedNodes'), 'coverage': r.coverage} for r in record.retrievals],
            'retrievalProgress': ({'requestTotal': progress.requestTotal, 'completedCount': progress.completedCount,
                                   'nextOffset': progress.nextOffset, 'status': progress.status, 'reason': progress.reason,
                                   'retrievalStage': progress.retrievalStage,
                                   'recordLimitReached': progress.nextOffset is not None and progress.completedCount >= MAX_RETRIEVALS}
                                  if progress else None),
            'proposalStatuses': [{'proposalId': p.proposal.proposalId, 'evidenceStatus': p.evidenceStatus,
                                  'confirmationStatus': p.confirmationStatus,
                                  'directionApplicability': next((c.status for c in p.validationChecks if c.checkType == 'DIRECTION_APPLICABILITY'), None),
                                  'recommendationEligible': p.evidenceStatus == 'SUPPORTED' and any(c.checkType == 'DIRECTION_APPLICABILITY' and c.status == 'PASS' for c in p.validationChecks)} for p in record.proposals],
            'executionAuthorized': False, 'factExecutionEvidenceStatus': 'NOT_CAPTURED_IN_G3'}


class _ArchivedRetrieval:
    """Trusted E6 snapshot adapter for the existing E5 claim validator."""
    def __init__(self, store, record):
        self.store, self.record = store, record

    def replay(self, decision):
        graph = self.store.load_graph(self.record.analysisId, self.record.revision, decision.analysisSubgraphId)
        return RetrievedKnowledge(decision=decision, subgraph=graph)


class SemanticAnalysisMCPService:
    def __init__(self, ontology, request_model, *, store=None):
        self.intent = IntentService()
        self.matching = EntityMatchingService(ontology)
        self.retrieval = RetrievalCoordinator(ontology, ResolutionService(ontology, self.matching), request_model=request_model)
        self._store_instance = store
        self._lock = RLock()

    @property
    def configured(self):
        return self._store_instance is not None or bool(os.environ.get(EVIDENCE_PATH_ENV, '').strip())

    def _store(self, *, create=False):
        if self._store_instance is None:
            path = os.environ.get(EVIDENCE_PATH_ENV, '').strip()
            if not path:
                raise EvidenceError(f'请在MCP环境变量中显式配置 {EVIDENCE_PATH_ENV}；未自动创建证据数据库')
            if not create and not Path(path).expanduser().is_file():
                raise EvidenceError('证据库尚不存在；请先提交DISCOVER创建分析记录')
            self._store_instance = SQLiteDecisionEvidenceStore(path)
        return self._store_instance

    def _latest(self, request):
        record = self._store().load(request.analysisId)
        if record is None or record.revision != request.expectedRevision:
            raise EvidenceError('分析不存在或版本已变化；先查询历史及最新记录')
        return record

    def _prepare_context(self, request: PrepareContextRequest) -> dict:
        # Reuse the public G3 operations, including their validation, locking,
        # revision history, response budgets and atomic snapshot persistence.
        # This is not a new semantic matcher or a proposal generator.
        if set(request.intent.intentTypes) == {'TRACEABILITY'}:
            raise EvidenceError('历史回溯请使用trace_analysis_evidence，不创建新分析记录')
        discovery = self.prepare_business_analysis(DiscoverRequest(action='DISCOVER', intent=request.intent))
        flags = {'entryProtocolVersion': 'I8.2.1-1.0', 'discoveryRevision': discovery['revision'],
                 'businessRowsAccessed': False, 'modelInvoked': False,
                 'directionValidated': False}
        if discovery['preparationStatus'] == 'NEEDS_MENTION_CLARIFICATION':
            return _bounded(dict(discovery, **flags, completedStages=['DISCOVER'],
                                 contextStatus='NEEDS_MENTION_CLARIFICATION',
                                 nextAction='请补充业务主题或指标线索；不猜测实体。'))
        # Exactly one existing EXPLORE page, using the existing default bounds.
        # A retrieved ambiguous candidate is never a chosen or confirmed entity.
        try:
            result = self.prepare_business_analysis(RetrieveRequest(action='RETRIEVE',
                analysisId=discovery['analysisId'], expectedRevision=discovery['revision']))
        except (EvidenceError, ValueError):
            # DISCOVER was already persisted; return the persisted ID so callers
            # can resume via existing RETRIEVE, rather than creating duplicate records.
            return _bounded(dict(discovery, **flags, completedStages=['DISCOVER'],
                                 contextStatus='RETRIEVAL_NOT_COMPLETED',
                                 nextAction='初步发现已保存；检查现有记录并按需使用RETRIEVE，不自动重试。'))
        progress = result['retrievalProgress']
        states = {m['matchStatus'] for m in result['matchStatuses']}
        review = bool(result['pendingMatchCount'] or states & {'AMBIGUOUS', 'CONFLICT', 'UNMATCHED', 'CANDIDATE'})
        if progress['status'] == 'NOT_REQUIRED':
            status = 'NO_RETRIEVAL_REQUIRED'
        elif review:
            status = 'NEEDS_SEMANTIC_REVIEW'
        elif not result['newGraphs']:
            status = 'RETRIEVAL_NOT_COMPLETED'
        elif progress['status'] == 'COMPLETE':
            status = 'EXPLORATORY_CONTEXT_READY'
        else:
            status = 'PARTIAL_CONTEXT'
        if review:
            next_action = ('查看真实候选及歧义；必要时SEMANTIC_CUES或CATALOG_PAGE后使用RETRIEVE。'
                           '探索子图仅为候选，不自动选定实体或方向。')
        elif status == 'NO_RETRIEVAL_REQUIRED':
            next_action = '本次无需扩展子图；历史问题使用trace_analysis_evidence。'
        elif not result['newGraphs']:
            next_action = '查看检索失败或缺口；不自动重试或扩大范围。'
        else:
            next_action = ('依据现有候选子图形成分析方向；仅在需要时FOCUSED或按需读取历史图证据，'
                           '再VALIDATE_PROPOSALS；不自动翻页或执行。')
        # No full graphs or repeated discovery payload. Exact records remain
        # retrievable by analysisId/revision through the original trace tool.
        # Attach the business projection of the one committed snapshot. Never
        # run G2 again or merge evidence from different graph revisions.
        if result['newGraphs']:
            gid = result['newGraphs'][0]['analysisSubgraphId']
            graph = self._store().load_graph(result['analysisId'], result['revision'], gid)
            result['businessContext'] = business_context(graph)
        return _bounded(dict(result, **flags,
                             completedStages=['DISCOVER','RETRIEVE'], contextStatus=status,
                             nextAction=next_action))

    def prepare_business_analysis(self, request: PreparationRequest) -> dict:
        """G3业务分析准备（不执行取数或计算）。DISCOVER提交结构化意图；CATALOG_PAGE查真实语义目录；RETRIEVE提供语义建议并召回；NEXT_RETRIEVAL_PAGE继续分页；VALIDATE_PROPOSALS提交结构化候选方向。使用服务器返回的analysisId和expectedRevision。证据查看用trace_analysis_evidence。任何候选均未获执行授权。"""
        request = TypeAdapter(PreparationRequest).validate_python(request)
        with self._lock:
            if isinstance(request, PrepareContextRequest):
                return self._prepare_context(request)
            if isinstance(request, ConclusionRecordRequest):
                return _bounded(ConclusionService(self._store()).record(request))
            if isinstance(request, (PlanCreateRequest, PlanRevisionRequest, PlanValidateRequest)):
                return _bounded(PlanService(self.retrieval.ontology, self._store()).prepare(request))
            if isinstance(request, DiscoverRequest):
                prepared = self.intent.prepare(request.intent)
                # Save the actual first page, not an unrequested whole catalogue.
                discoveries = self.matching.match(prepared.intent, catalog_limit=8)
                record = AnalysisRecord(analysisId=new_analysis_id(), intent=prepared.intent, discoveryResults=discoveries)
                output = dict(_summary(record), preparationStatus=prepared.preparationStatus,
                              discoveries=[_discovery_summary(d) for d in discoveries],
                              nextAction='RETRIEVE EXPLORE for broad questions; CATALOG_PAGE only for material unresolved terms; ask scope before FOCUSED')
                _bounded(output)
                self._store(create=True).save(record)
                return output
            record = self._latest(request)
            if isinstance(request, SemanticCuesRequest):
                return _bounded(semantic_cues(self.matching, record, request))
            if isinstance(request, CatalogRequest):
                mention = next((m for m in record.intent.semanticMentions if m.mentionId == request.mentionId), None)
                if mention is None:
                    raise EvidenceError('语义术语不属于本分析')
                catalog = self.matching.catalog_page(mention, offset=request.offset, limit=request.limit)
                return _bounded({'analysisId': record.analysisId, 'revision': record.revision,
                                 'catalog': _dump(catalog), 'catalogScope': 'CURRENT_ONTOLOGY_REVIEW_NOT_HISTORICAL_SNAPSHOT',
                                 'executionAuthorized': False})
            if isinstance(request, ValidateDirectionsRequest):
                request = _expand_directions(self._store(), record, request)
            if isinstance(request, ValidateRequest):
                if record.retrievalProgress is None:
                    raise EvidenceError('先完成候选知识召回，再提交候选分析方向')
                validator = AnalysisProposalValidator(_ArchivedRetrieval(self._store(), record))
                proposals = validator.validate(record, request.proposals)
                updated = AnalysisRecord.model_validate(dict(_dump(record), revision=record.revision + 1,
                                                              proposals=[_dump(p) for p in proposals]))
                output = dict(_summary(updated), validationScope='HISTORICAL_RETRIEVED_ONTOLOGY_NOT_CURRENT_REVALIDATION',
                              proposalDecisions=[_proposal_summary(p) for p in proposals],
                              directionProtocolVersion='I8.2.3-1.0', freeTextVerified=False,
                              nextAction='Only recommendationEligible=true is knowledge-supported; all directions remain unconfirmed. Stop and clarify failed checks.')
                _bounded(output)
                self._store().save(updated)
                return output
            continuing = isinstance(request, NextPageRequest)
            if continuing:
                progress = record.retrievalProgress
                if progress is None or progress.nextOffset is None or record.proposals:
                    raise EvidenceError('没有可继续的检索分页；若需新检索，请使用RETRIEVE')
                suggestions, reviewed, limits, offset = progress.suggestions, progress.reviewedMentionIds, progress.traversalLimits, progress.nextOffset
                stage, seeds, needs, reason_scope = progress.retrievalStage, progress.focusSeeds, progress.focusNeeds, progress.scopeReason
                old_retrievals, old_failures = record.retrievals, record.retrievalFailures
            else:
                prior = record.retrievalProgress
                suggestions = request.suggestions if request.suggestions is not None else (prior.suggestions if prior else [])
                reviewed = request.reviewedMentionIds if request.reviewedMentionIds is not None else (prior.reviewedMentionIds if prior else [])
                limits, offset = request.traversalLimits, 0
                stage, seeds, needs, reason_scope = request.retrievalStage, request.focusSeeds, request.focusNeeds, request.scopeReason
                if stage == 'EXPLORE':
                    if seeds or needs or reason_scope:
                        raise EvidenceError('探索阶段不接受定向范围；请使用FOCUSED')
                    if limits is None:
                        limits = {'maxDepth': 2, 'maxNodes': 40, 'maxEdges': 70}
                elif not seeds or not needs or not reason_scope:
                    raise EvidenceError('FOCUSED须明确保留种子、知识需求和范围理由；理由不是用户授权证明')
                old_retrievals, old_failures = [], []
            if offset >= MAX_RETRIEVALS:
                raise EvidenceError('本轮最多保留50条检索决策；请缩小问题范围，不静默丢弃剩余候选')
            if stage == 'EXPLORE' and request.limit != 1:
                raise EvidenceError('探索阶段每次仅召回一个候选子图；明确范围后使用FOCUSED')
            batch = self.retrieval.retrieve(record.intent, suggestions, reviewed_mention_ids=reviewed,
                                            offset=offset, limit=min(request.limit, MAX_RETRIEVALS-offset), traversal_limits=limits,
                                            retrieval_stage=stage, focus_seeds=seeds, focus_needs=needs)
            if continuing and (batch.requestTotal != progress.requestTotal or batch.resolution.matches != record.matches
                               or batch.resolution.pendingReviews != record.pendingMatchReviews):
                raise EvidenceError('分页期间候选匹配发生变化；请重新发起RETRIEVE保留独立历史版本')
            decisions = old_retrievals + [item.decision for item in batch.retrieved] + [fail.decision for fail in batch.failures]
            failures = old_failures + batch.failures
            status, reason = batch.status, batch.reason
            if continuing and batch.nextOffset is None and not failures and not batch.resolution.pendingReviews and all(
                d.coverage == 'COMPLETE' for d in decisions) and all(m.matchStatus not in ('UNMATCHED', 'CONFLICT') for m in batch.resolution.matches):
                status, reason = 'COMPLETE', '本轮所有计划候选知识检索均已完成；不表示用户确认或允许执行。'
            progress = RetrievalProgress(suggestions=suggestions, reviewedMentionIds=reviewed, traversalLimits=limits,
                                         retrievalStage=stage, focusSeeds=seeds, focusNeeds=needs, scopeReason=reason_scope,
                                         requestTotal=batch.requestTotal, completedCount=len(decisions), nextOffset=batch.nextOffset,
                                         status=status, reason=reason)
            updated = AnalysisRecord.model_validate(dict(_dump(record), revision=record.revision+1,
                matches=[_dump(m) for m in batch.resolution.matches], pendingMatchReviews=[_dump(m) for m in batch.resolution.pendingReviews],
                retrievals=[_dump(d) for d in decisions], retrievalFailures=[_dump(f) for f in failures], retrievalProgress=_dump(progress), proposals=[]))
            output = dict(_summary(updated), matchStatuses=[_match_summary(m) for m in updated.matches],
                newGraphs=[_graph_preview(x) for x in batch.retrieved],
                failures=[{'retrievalId': f.decision.retrievalId, 'reason': f.reason} for f in batch.failures],
                nextAction=('STOP_AND_CLARIFY_SCOPE: present up to 3 tentative directions; do not auto-expand remaining pages, formulas or sources' if stage == 'EXPLORE'
                            else 'Use only necessary graph pages or OBJECT for exact evidence; validate selected directions; stop when sufficient'))
            _bounded(output)
            self._store().save(updated, batch.retrieved)
            return output

    def trace_analysis_evidence(self, request: TraceRequest) -> dict:
        """G3历史证据回溯（只读）。RECORD查看指定修订和分节记录；HISTORY查看版本链；GRAPH_PAGE查看历史子图节点/边/缺口；OBJECT从节点或关系反查分析方向及声明。G5 EXECUTION_TRACE按真实executionId分节查询执行证据，history按明确analysisPlanId及revision列出执行；仅查询历史，不重新取数或计算。使用真实标识，不接受客户端提交的证据或执行授权。"""
        request = TypeAdapter(TraceRequest).validate_python(request)
        with self._lock:
            store = self._store()
            if isinstance(request, ConclusionFindRequest):
                return _bounded(ConclusionService(store).find(request))
            if isinstance(request, ConclusionTraceRequest):
                return _bounded(ConclusionService(store).trace(request))
            if isinstance(request, ExecutionTraceRequest):
                return _bounded(ExecutionTraceService(store).trace(request))
            if isinstance(request, PlanTraceRequest):
                return _bounded(PlanService(self.retrieval.ontology, store).trace(request))
            record = store.load(request.analysisId, request.revision)
            if record is None:
                raise EvidenceError('分析版本不存在')
            if isinstance(request, RelationOverviewRequest):
                return _bounded(relation_overview(store, record, request))
            if isinstance(request, BusinessContextRequest):
                graph = store.load_graph(record.analysisId, record.revision, request.graphId)
                return _bounded(dict(business_context(graph, group=request.group, offset=request.offset,
                                                      limit=request.limit),
                                     analysisId=record.analysisId, revision=record.revision))
            base = {'analysisId': record.analysisId, 'revision': record.revision, 'executionAuthorized': False,
                    'traceScope': 'ANALYSIS_DECISION_AND_ONTOLOGY_KNOWLEDGE',
                    'factExecutionEvidenceStatus': 'NOT_CAPTURED_IN_G3', 'conclusionEvidenceStatus': 'NOT_CAPTURED_IN_G3'}
            if isinstance(request, TraceHistoryRequest):
                history = [x for x in store.history(record.analysisId) if x['revision'] <= record.revision]
                return _bounded(dict(base, history=_page(history, request.offset, request.limit)))
            if isinstance(request, TraceObjectRequest):
                result = DecisionTraceService(store).trace_object(record.analysisId, record.revision, request.graphId,
                                entity=_dump(request.entity) if request.entity else None, edge_id=request.edgeId)
                return _bounded(dict(base, **{k: v for k, v in result.items() if k not in base}))
            if isinstance(request, TraceGraphRequest):
                graph = store.load_graph(record.analysisId, record.revision, request.graphId)
                if request.section == 'metadata':
                    data = {k: v for k, v in graph.items() if not isinstance(v, list) and k != 'coverage'}
                    data['sectionCounts'] = {k: len(v) for k, v in graph.items() if isinstance(v, list)}
                else:
                    data = graph[request.section]
                if request.detail == 'summary':
                    if request.section == 'nodes': data = [_node_summary(n) for n in data]
                    elif request.section == 'edges': data = [_edge_summary(e) for e in data]
                    elif request.section == 'coverage': data = {k: v for k, v in data.items() if k != 'frontier'}
                if isinstance(data, list):
                    data = _page(data, request.offset, request.limit)
                elif request.offset:
                    raise EvidenceError('非列表证据不支持分页偏移')
                return _bounded(dict(base, analysisSubgraphId=request.graphId, section=request.section, data=data, detail=request.detail,
                                     snapshotStatus='HISTORICAL_SNAPSHOT'))
            if request.section == 'summary':
                if request.offset:
                    raise EvidenceError('摘要不支持分页偏移')
                return _bounded(dict(base, **{k: v for k, v in _summary(record).items() if k not in base}))
            data = _dump(record)[request.section]
            if request.detail == 'summary':
                if request.section == 'discoveryResults': data = [_discovery_summary(d) for d in record.discoveryResults]
                elif request.section == 'matches': data = [_match_summary(m) for m in record.matches]
                elif request.section == 'proposals': data = [_proposal_summary(p) for p in record.proposals]
            if isinstance(data, list):
                data = _page(data, request.offset, request.limit)
            elif request.offset:
                raise EvidenceError('非列表证据不支持分页偏移')
            return _bounded(dict(base, section=request.section, data=data, detail=request.detail))
