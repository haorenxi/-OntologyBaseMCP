"""G3-E1: strict runtime contracts; structural validation is not knowledge validation.

Inputs from an LLM never confer a verified match or authorization. Result
records are to be constructed by the corresponding service after checking the
actual ontology / G2 snapshot. This module does not query data, invoke G2,
execute calculations, or persist evidence.
"""
from __future__ import annotations

from typing import Annotated, Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator


# Keep the original user text verbatim; identifiers and labels cannot be blank
# or carry leading/trailing whitespace. Do not silently normalize input IDs.
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^\S(?:[\s\S]*\S)?$")]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^\S+$")]
ReasonText = Annotated[str, StringConstraints(min_length=1, max_length=2048, pattern=r"^\S(?:[\s\S]*\S)?$")]
OriginalText = Annotated[str, StringConstraints(min_length=1, max_length=8192)]
SourcePath = Annotated[str, StringConstraints(max_length=2048, pattern=r"^(?:/.*)?$")]
GraphId = Annotated[str, StringConstraints(pattern=r"^analysis:[0-9a-f]{64}$")]
EdgeId = Annotated[str, StringConstraints(pattern=r"^edge:[0-9a-f]{64}$")]

IntentType = Literal[
    "KNOWLEDGE_EXPLORATION", "BUSINESS_ANALYSIS", "SEMANTIC_EXPLANATION",
    "FACT_QUERY", "TRACEABILITY",
]
Origin = Literal["EXPLICIT", "INFERRED", "UNRESOLVED"]
KnowledgeNeedType = Literal["INDICATOR_DISCOVERY", "BUSINESS_MEANING", "CALCULATION_LOGIC", "DATA_PROVENANCE", "ANALYSIS_DECISION"]
ProposalDirection = Literal["DOMAIN_EXPLORATION", "CROSS_DOMAIN_EXPLORATION", "DECOMPOSITION", "COMPARISON", "RULE_INTERPRETATION", "PROVENANCE"]
ClaimStatus = Literal["VERIFIED", "UNSUPPORTED", "INVALID", "HYPOTHESIS"]
SeedType = Literal["BusinessDomain", "IndicatorConcept", "IndicatorSpecification", "BusinessRule"]
# The actual nine G1 entity types. Only SeedType is allowed for semantic seeds.
EntityType = Literal[
    "BusinessDomain", "IndicatorConcept", "IndicatorSpecification", "BusinessRule",
    "CalculationExpression", "CalculationDataInput", "DataSource",
    "SpecificationSourceBinding", "OperandSpecificationBinding",
]
ContextField = Literal["organization", "organizationLevel", "targetPeriod", "comparisonPeriod", "scope", "purpose"]
MatchType = Literal["EXACT_ID", "EXACT_NAME", "REGISTERED_ALIAS", "KEYWORD_MATCH", "DEFINITION_MATCH", "SEMANTIC_MATCH"]
MatchStatus = Literal["RESOLVED", "CANDIDATE", "AMBIGUOUS", "CONFLICT", "UNMATCHED"]
CheckStatus = Literal["PASS", "FAIL", "NEEDS_CONFIRMATION", "NOT_CHECKED"]
ProposalStatus = Literal["SUPPORTED", "NEEDS_CLARIFICATION", "UNSUPPORTED", "INVALID"]
CoverageStatus = Literal["COMPLETE", "TRUNCATED"]
DiscoveryStatus = Literal["LEXICAL_CANDIDATES", "NEEDS_SEMANTIC_REVIEW", "NO_ELIGIBLE_ENTITIES"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True,
                              validate_assignment=True, revalidate_instances="always")


T = TypeVar("T", bound=Contract)


def validate_contract(model: type[T], value: T | dict) -> T:
    """Revalidate at service boundaries, including mutated / constructed models."""
    return model.model_validate(value.model_dump(mode="python") if isinstance(value, model) else value)


def _unique(values, label):
    values = list(values)
    if len(set(values)) != len(values):
        raise ValueError(f"duplicate {label}")


class IntentStatement(Contract):
    text: ReasonText
    origin: Origin
    # Verbatim anchor in originalQuestion; not a fabricated reasoning trace.
    sourceText: ShortText | None = None

    @model_validator(mode="after")
    def explicit_requires_anchor(self):
        if self.origin == "EXPLICIT" and self.sourceText != self.text:
            raise ValueError("explicit information must quote its sourceText verbatim; mark interpretation as INFERRED")
        return self


class SemanticMention(IntentStatement):
    mentionId: Identifier
    expectedEntityTypes: list[SeedType] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def unique_types(self):
        _unique(self.expectedEntityTypes, "expected entity type")
        return self


class ContextMention(IntentStatement):
    field: ContextField


class KnowledgeNeed(IntentStatement):
    """Semantic knowledge demand, not a caller-supplied G2 graph profile."""
    needType: KnowledgeNeedType


class AnalysisIntent(Contract):
    """LLM input only: no resolved ontology IDs, executable query or authorization."""
    originalQuestion: OriginalText
    intentTypes: list[IntentType] = Field(min_length=1, max_length=5)
    semanticMentions: list[SemanticMention] = Field(default_factory=list, max_length=50)
    analysisRequests: list[IntentStatement] = Field(default_factory=list, max_length=30)
    contextMentions: list[ContextMention] = Field(default_factory=list, max_length=30)
    traceabilityRequests: list[IntentStatement] = Field(default_factory=list, max_length=30)
    knowledgeNeeds: list[KnowledgeNeed] = Field(default_factory=list, max_length=30)
    unresolvedItems: list[ShortText] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def verify_original(self):
        if not self.originalQuestion.strip():
            raise ValueError("originalQuestion must not be blank")
        _unique(self.intentTypes, "intent type")
        _unique((m.mentionId for m in self.semanticMentions), "mention ID")
        for item in [*self.semanticMentions, *self.analysisRequests,
                     *self.contextMentions, *self.traceabilityRequests, *self.knowledgeNeeds]:
            if item.sourceText is not None and item.sourceText not in self.originalQuestion:
                raise ValueError("sourceText must appear verbatim in originalQuestion")
        return self


class PreparedIntent(Contract):
    """Canonical transport of the submitted intent, not proof of semantic truth."""
    intent: AnalysisIntent
    intentFingerprint: Annotated[str, StringConstraints(pattern=r"^intent:[0-9a-f]{64}$")]
    preparationStatus: Literal["READY_FOR_MATCHING", "NEEDS_MENTION_CLARIFICATION"]

    @model_validator(mode="after")
    def status_matches_intent(self):
        if (self.preparationStatus == "READY_FOR_MATCHING") != bool(self.intent.semanticMentions):
            raise ValueError("preparation status must agree with available semantic mentions")
        return self


class EntityRef(Contract):
    entityType: EntityType
    entityId: Identifier

    def key(self) -> tuple[str, str]:
        return self.entityType, self.entityId


class SeedRef(EntityRef):
    entityType: SeedType


class SourceOrigin(Contract):
    """Matches existing G1 origin shape, not a filesystem access instruction."""
    sourceFile: ShortText
    sourcePath: SourcePath


class MappingSource(Contract):
    mappingId: Identifier
    origins: list[SourceOrigin] = Field(min_length=1, max_length=200)


class ValidationCheck(Contract):
    checkType: Identifier
    status: CheckStatus
    reason: ReasonText


class MatchEvidenceHint(Contract):
    """An LLM-quoted field fragment, not a trusted source reference."""
    field: ShortText
    text: ReasonText


class MatchSuggestion(Contract):
    """Optional LLM recommendation; no trusted status or source fields."""
    mentionId: Identifier
    target: SeedRef
    proposedReason: ReasonText
    evidenceHints: list[MatchEvidenceHint] = Field(default_factory=list, max_length=10)


class SuggestionDecision(Contract):
    suggestion: MatchSuggestion
    decision: Literal["RETAIN", "EXCLUDE"]
    code: Identifier
    reason: ReasonText


class MatchCandidate(Contract):
    """Service-produced candidate, backed by the existing entity source index."""
    entity: SeedRef
    entityName: ShortText
    matchType: MatchType
    matchedField: ShortText | None = None
    matchedText: ReasonText | None = None
    entityStatus: ShortText | None = None
    sources: list[MappingSource] = Field(min_length=1, max_length=200)
    decision: Literal["RETAIN", "EXCLUDE"]
    decisionReason: ReasonText
    validationChecks: list[ValidationCheck] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def coherent_decision(self):
        _unique((c.checkType for c in self.validationChecks), "check type")
        if self.decision == "RETAIN" and any(c.status == "FAIL" for c in self.validationChecks):
            raise ValueError("a retained candidate cannot have a failed validation check")
        if self.matchType in ("EXACT_ID", "EXACT_NAME", "REGISTERED_ALIAS", "KEYWORD_MATCH", "DEFINITION_MATCH"):
            if self.matchedField is None or self.matchedText is None:
                raise ValueError("record the matching field and text for a concrete match")
        return self


class EntityMatchResult(Contract):
    mentionId: Identifier
    originalMention: ReasonText
    expectedEntityTypes: list[SeedType] = Field(min_length=1, max_length=4)
    candidates: list[MatchCandidate] = Field(default_factory=list, max_length=300)
    matchStatus: MatchStatus
    unresolvedItems: list[ShortText] = Field(default_factory=list, max_length=50)
    decisionReason: ReasonText
    suggestionDecisions: list[SuggestionDecision] = Field(default_factory=list, max_length=300)

    @model_validator(mode="after")
    def coherent_status(self):
        _unique(self.expectedEntityTypes, "expected entity type")
        _unique((c.entity.key() for c in self.candidates), "entity candidate")
        _unique((d.suggestion.target.key() for d in self.suggestionDecisions), "suggestion decision")
        kept = [c for c in self.candidates if c.decision == "RETAIN"]
        kept_keys = {c.entity.key() for c in kept}
        for d in self.suggestionDecisions:
            if d.suggestion.mentionId != self.mentionId:
                raise ValueError("suggestion decision must reference the same mention")
            if d.decision == "RETAIN" and d.suggestion.target.key() not in kept_keys:
                raise ValueError("retained suggestion must reference a retained entity candidate")
        if any(c.entity.entityType not in self.expectedEntityTypes for c in kept):
            raise ValueError("retained candidate must match an expected entity type")
        if self.matchStatus == "RESOLVED":
            if len(kept) != 1 or self.unresolvedItems or any(
                c.status != "PASS" for c in kept[0].validationChecks
            ):
                raise ValueError("RESOLVED requires one retained, fully checked candidate and no unresolved items")
        elif self.matchStatus == "CANDIDATE" and not kept:
            raise ValueError("CANDIDATE requires a retained candidate")
        elif self.matchStatus == "AMBIGUOUS" and len(kept) < 2:
            raise ValueError("AMBIGUOUS requires at least two retained alternatives")
        elif self.matchStatus in ("CONFLICT", "UNMATCHED") and kept:
            raise ValueError("blocked / unmatched result cannot supply retained seeds")
        return self


class PendingMatchReview(Contract):
    """Do not declare UNMATCHED before requested semantic review is performed."""
    mentionId: Identifier
    reason: ReasonText
    suggestionDecisions: list[SuggestionDecision] = Field(default_factory=list, max_length=300)

    @model_validator(mode="after")
    def same_mention(self):
        _unique((d.suggestion.target.key() for d in self.suggestionDecisions), "pending suggestion target")
        if any(d.suggestion.mentionId != self.mentionId or d.decision != "EXCLUDE" for d in self.suggestionDecisions):
            raise ValueError("pending semantic review cannot contain a retained suggestion")
        return self


class ResolutionBatch(Contract):
    matches: list[EntityMatchResult] = Field(default_factory=list, max_length=100)
    pendingReviews: list[PendingMatchReview] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def distinct_mentions(self):
        _unique([m.mentionId for m in self.matches] + [r.mentionId for r in self.pendingReviews], "resolved/pending mention")
        return self


class CatalogEntry(Contract):
    """Compact registered entity data for LLM review, not a matched entity.

    Full mapping sources are attached to lexical candidates and to later verified
    semantic selections, instead of duplicating them for every catalogue entry.
    """
    entity: SeedRef
    entityName: ShortText
    attributes: dict[ShortText, JsonValue]
    entityStatus: ShortText | None = None


class CandidateCatalog(Contract):
    mentionId: Identifier
    entries: list[CatalogEntry] = Field(default_factory=list, max_length=100)
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    nextOffset: int | None = Field(default=None, ge=1)
    coverage: Literal["COMPLETE", "PAGINATED"]

    @model_validator(mode="after")
    def check_page(self):
        _unique((e.entity.key() for e in self.entries), "catalogue entity")
        if self.offset > self.total or len(self.entries) != min(self.limit, self.total-self.offset):
            raise ValueError("catalogue page size or offset does not match total")
        end = self.offset + len(self.entries)
        expected_next = end if end < self.total else None
        if self.nextOffset != expected_next:
            raise ValueError("catalogue nextOffset does not match page coverage")
        if (self.coverage == "COMPLETE") != (self.offset == 0 and end == self.total):
            raise ValueError("catalogue coverage must distinguish partial pages")
        return self


class CandidateDiscoveryResult(Contract):
    """Discovery is deliberately separate from final match resolution (E3)."""
    mentionId: Identifier
    originalMention: ReasonText
    expectedEntityTypes: list[SeedType] = Field(min_length=1, max_length=4)
    lexicalCandidates: list[MatchCandidate] = Field(default_factory=list, max_length=300)
    lexicalTotal: int = Field(ge=0)
    lexicalTruncated: bool = False
    discoveryStatus: DiscoveryStatus
    catalog: CandidateCatalog | None = None
    decisionReason: ReasonText

    @model_validator(mode="after")
    def check_discovery(self):
        _unique(self.expectedEntityTypes, "expected entity type")
        _unique((c.entity.key() for c in self.lexicalCandidates), "lexical candidate")
        if any(c.entity.entityType not in self.expectedEntityTypes or c.decision != "RETAIN"
               or c.matchType == "SEMANTIC_MATCH" for c in self.lexicalCandidates):
            raise ValueError("lexical candidates must be retained within expected entity types")
        if self.lexicalTotal < len(self.lexicalCandidates) or self.lexicalTruncated != (self.lexicalTotal > len(self.lexicalCandidates)):
            raise ValueError("lexical total / truncation mismatch")
        if (self.discoveryStatus == "LEXICAL_CANDIDATES") != bool(self.lexicalCandidates):
            raise ValueError("discovery status does not match lexical candidates")
        if self.catalog is not None:
            if self.catalog.mentionId != self.mentionId or any(e.entity.entityType not in self.expectedEntityTypes for e in self.catalog.entries):
                raise ValueError("catalogue must belong to the same mention and expected types")
            if self.catalog.total < self.lexicalTotal:
                raise ValueError("lexical candidates cannot exceed eligible catalogue entities")
        if self.discoveryStatus == "NEEDS_SEMANTIC_REVIEW" and (self.catalog is None or not self.catalog.total):
            raise ValueError("semantic review requires a nonempty eligible catalogue")
        if self.discoveryStatus == "NO_ELIGIBLE_ENTITIES" and (self.catalog is None or self.catalog.total):
            raise ValueError("NO_ELIGIBLE_ENTITIES requires an empty catalogue")
        return self


class GraphEvidenceRef(Contract):
    """Reference to authentic G2 evidence; existence checks belong to G3 services."""
    analysisSubgraphId: GraphId
    nodeRefs: list[EntityRef] = Field(default_factory=list, max_length=1000)
    edgeIds: list[EdgeId] = Field(default_factory=list, max_length=3000)

    @model_validator(mode="after")
    def unique_refs(self):
        _unique((n.key() for n in self.nodeRefs), "graph node reference")
        _unique(self.edgeIds, "graph edge reference")
        if not self.nodeRefs and not self.edgeIds:
            raise ValueError("graph evidence must refer to at least one node or edge")
        return self


class RetrievalDecision(Contract):
    """Server-generated request record. E4 MUST validate it with the actual G2
    AnalysisSubgraphRequest rather than duplicating its transport schema here.
    """
    retrievalId: Identifier
    mentionIds: list[Identifier] = Field(min_length=1, max_length=50)
    request: dict[str, JsonValue]
    parameterReasons: dict[ShortText, ReasonText] = Field(min_length=1, max_length=30)
    analysisSubgraphId: GraphId | None = None
    coverage: CoverageStatus | None = None

    @model_validator(mode="after")
    def check_result_link(self):
        _unique(self.mentionIds, "retrieval mention ID")
        if (self.analysisSubgraphId is None) != (self.coverage is None):
            raise ValueError("retrieved graph ID and coverage must be recorded together")
        if not self.request:
            raise ValueError("G2 request must not be empty")
        return self


class RetrievedKnowledge(Contract):
    """Transient result: the authoritative G2 graph is not a new G3 graph schema.

    The retrieval service must obtain it itself, not accept caller-supplied graph
    evidence. The record keeps only its request, identity and coverage.
    """
    decision: RetrievalDecision
    subgraph: dict[str, JsonValue]

    @model_validator(mode="after")
    def check_graph_link(self):
        coverage = self.subgraph.get("coverage")
        if (self.decision.analysisSubgraphId is None
            or self.subgraph.get("analysisSubgraphId") != self.decision.analysisSubgraphId
            or self.subgraph.get("subgraphType") != "ANALYSIS_CANDIDATE"
            or not isinstance(coverage, dict)
            or coverage.get("retrievalCoverage") != self.decision.coverage):
            raise ValueError("G2 graph identity / type / coverage does not match the recorded retrieval")
        return self


class RetrievalFailure(Contract):
    decision: RetrievalDecision
    code: Literal["G2_TRAVERSAL_ERROR"]
    reason: ReasonText

    @model_validator(mode="after")
    def not_retrieved(self):
        if self.decision.analysisSubgraphId is not None:
            raise ValueError("failed retrieval cannot claim a generated graph")
        return self


class SemanticRetrievalBatch(Contract):
    """Result of server-side E3 resolution and bounded G2 retrieval scheduling."""
    resolution: ResolutionBatch
    retrieved: list[RetrievedKnowledge] = Field(default_factory=list, max_length=16)
    failures: list[RetrievalFailure] = Field(default_factory=list, max_length=16)
    requestTotal: int = Field(ge=0)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(ge=1, le=16)
    nextOffset: int | None = Field(default=None, ge=1)
    status: Literal["COMPLETE", "PARTIAL", "BLOCKED", "NOT_REQUIRED"]
    reason: ReasonText

    @model_validator(mode="after")
    def check_batch(self):
        completed = len(self.retrieved) + len(self.failures)
        if self.offset > self.requestTotal or completed != min(self.limit, self.requestTotal - self.offset):
            raise ValueError("retrieval batch count / offset mismatch")
        end = self.offset + completed
        if self.nextOffset != (end if end < self.requestTotal else None):
            raise ValueError("retrieval pagination mismatch")
        decisions = [x.decision for x in self.retrieved] + [x.decision for x in self.failures]
        _unique((d.retrievalId for d in decisions), "retrieval decision")
        matched = {m.mentionId for m in self.resolution.matches if m.matchStatus not in ("CONFLICT", "UNMATCHED")}
        if any(not set(d.mentionIds) <= matched for d in decisions):
            raise ValueError("retrieval decision must reference eligible matches in this batch")
        unresolved = bool(self.resolution.pendingReviews or any(m.matchStatus in ("CONFLICT", "UNMATCHED") for m in self.resolution.matches))
        incomplete = bool(self.offset or self.nextOffset is not None or self.failures or unresolved
                          or any(x.decision.coverage != "COMPLETE" for x in self.retrieved))
        if self.status == "COMPLETE" and (not self.requestTotal or incomplete):
            raise ValueError("complete batch cannot hide deferred, blocked or truncated retrieval")
        if self.status in ("BLOCKED", "NOT_REQUIRED") and self.requestTotal:
            raise ValueError("blocked or unnecessary retrieval cannot contain scheduled requests")
        if self.status == "PARTIAL" and (not self.requestTotal or not incomplete):
            raise ValueError("partial batch must have a scheduled request and an incomplete condition")
        return self


class EntityClaim(Contract):
    claimId: Identifier
    kind: Literal["ENTITY_PRESENT"]
    analysisSubgraphId: GraphId
    entity: EntityRef


class RelationClaim(Contract):
    claimId: Identifier
    kind: Literal["RELATION_PRESENT"]
    analysisSubgraphId: GraphId
    edgeId: EdgeId
    relationType: Identifier
    fromEntity: EntityRef
    toEntity: EntityRef
    expectedAttributes: dict[ShortText, JsonValue] = Field(default_factory=dict, max_length=30)


class PropertyClaim(Contract):
    claimId: Identifier
    kind: Literal["PROPERTY_EQUALS"]
    analysisSubgraphId: GraphId
    entity: EntityRef
    propertyName: ShortText
    expectedValue: JsonValue


class HypothesisClaim(Contract):
    claimId: Identifier
    kind: Literal["BUSINESS_HYPOTHESIS"]
    hypothesis: ReasonText


KnowledgeClaim = Annotated[EntityClaim | RelationClaim | PropertyClaim | HypothesisClaim, Field(discriminator="kind")]


class ClaimVerification(Contract):
    claim: KnowledgeClaim
    status: ClaimStatus
    reason: ReasonText
    observedValue: JsonValue = None
    evidence: list[GraphEvidenceRef] = Field(default_factory=list, max_length=10)
    sources: list[MappingSource] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def valid_claim_evidence(self):
        if self.status == "VERIFIED" and (not self.evidence or not self.sources or self.claim.kind == "BUSINESS_HYPOTHESIS"):
            raise ValueError("verified claim requires real knowledge evidence and cannot be a business hypothesis")
        if self.claim.kind == "BUSINESS_HYPOTHESIS" and self.status != "HYPOTHESIS":
            raise ValueError("business hypothesis is not a verified ontology fact")
        return self


class GraphKnowledgeStatus(Contract):
    analysisSubgraphId: GraphId
    coverage: CoverageStatus
    knowledgeIntegrity: Literal["COMPLETE", "HAS_GAPS"]
    gapCodes: list[Identifier] = Field(default_factory=list, max_length=100)
    reviewWarningCodes: list[Identifier] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique_codes(self):
        _unique(self.gapCodes, "knowledge gap code")
        _unique(self.reviewWarningCodes, "review warning code")
        return self


class AnalysisProposal(Contract):
    """LLM candidate direction. Evidence hints are untrusted until checked."""
    proposalId: Identifier
    title: ShortText
    objective: ReasonText
    targets: list[SeedRef] = Field(min_length=1, max_length=100)
    proposedReason: ReasonText
    evidenceHints: list[GraphEvidenceRef] = Field(default_factory=list, max_length=20)
    directionType: ProposalDirection | None = None
    knowledgeClaims: list[KnowledgeClaim] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def unique_targets(self):
        _unique((t.key() for t in self.targets), "proposal target")
        _unique((c.claimId for c in self.knowledgeClaims), "proposal knowledge claim ID")
        graph_ids = {e.analysisSubgraphId for e in self.evidenceHints} | {
            c.analysisSubgraphId for c in self.knowledgeClaims if c.kind != "BUSINESS_HYPOTHESIS"}
        if len(graph_ids) > 20:
            raise ValueError("proposal may reference at most 20 graphs")
        return self


class ValidatedProposal(Contract):
    """Service result, not an executable plan or a user-confirmed direction."""
    proposal: AnalysisProposal
    evidenceStatus: ProposalStatus
    verifiedEvidence: list[GraphEvidenceRef] = Field(default_factory=list, max_length=20)
    validationChecks: list[ValidationCheck] = Field(min_length=1, max_length=50)
    decisionReason: ReasonText
    limitations: list[ReasonText] = Field(default_factory=list, max_length=100)
    claimVerifications: list[ClaimVerification] = Field(default_factory=list, max_length=50)
    graphStatuses: list[GraphKnowledgeStatus] = Field(default_factory=list, max_length=20)
    confirmationStatus: Literal["NOT_CONFIRMED"] = "NOT_CONFIRMED"

    @model_validator(mode="after")
    def coherent_evidence(self):
        _unique((c.checkType for c in self.validationChecks), "proposal check type")
        claim_map = {c.claimId: c for c in self.proposal.knowledgeClaims}
        _unique((c.claim.claimId for c in self.claimVerifications), "claim verification")
        _unique((g.analysisSubgraphId for g in self.graphStatuses), "proposal graph status")
        if any(claim_map.get(c.claim.claimId) != c.claim for c in self.claimVerifications):
            raise ValueError("claim verification must reference the original submitted claim")
        if self.evidenceStatus == "SUPPORTED":
            if not self.verifiedEvidence or any(c.status != "PASS" for c in self.validationChecks):
                raise ValueError("SUPPORTED requires verified evidence and passed checks")
            if self.proposal.directionType is None or not claim_map or len(self.claimVerifications) != len(claim_map) or any(c.status != "VERIFIED" for c in self.claimVerifications):
                raise ValueError("SUPPORTED requires an explicit direction and verification of each submitted knowledge claim")
            nodes = {n.key() for e in self.verifiedEvidence for n in e.nodeRefs}
            if not {t.key() for t in self.proposal.targets} <= nodes:
                raise ValueError("each supported target requires a verified node reference")
        return self


class RetrievalProgress(Contract):
    """Server-owned pagination context for one retrieval round."""
    retrievalStage: Literal["LEGACY_FULL", "EXPLORE", "FOCUSED"] = "LEGACY_FULL"
    focusSeeds: list[SeedRef] = Field(default_factory=list, max_length=10)
    focusNeeds: list[KnowledgeNeedType] = Field(default_factory=list, max_length=5)
    scopeReason: ReasonText | None = None
    suggestions: list[MatchSuggestion] = Field(default_factory=list, max_length=300)
    reviewedMentionIds: list[Identifier] = Field(default_factory=list, max_length=50)
    traversalLimits: dict[str, JsonValue] | None = None
    requestTotal: int = Field(ge=0)
    completedCount: int = Field(ge=0, le=50)
    nextOffset: int | None = Field(default=None, ge=1)
    status: Literal["COMPLETE", "PARTIAL", "BLOCKED", "NOT_REQUIRED"]
    reason: ReasonText

    @model_validator(mode="after")
    def check_progress(self):
        if self.completedCount > self.requestTotal or self.nextOffset != (self.completedCount if self.completedCount < self.requestTotal else None):
            raise ValueError("retrieval progress must retain its actual pagination boundary")
        return self


class AnalysisRecord(Contract):
    """G3 decision record, designed for evidence storage but not persisted here."""
    analysisId: Identifier
    revision: int = Field(default=1, ge=1)
    intent: AnalysisIntent
    discoveryResults: list[CandidateDiscoveryResult] = Field(default_factory=list, max_length=50)
    matches: list[EntityMatchResult] = Field(default_factory=list, max_length=100)
    pendingMatchReviews: list[PendingMatchReview] = Field(default_factory=list, max_length=100)
    retrievals: list[RetrievalDecision] = Field(default_factory=list, max_length=50)
    retrievalFailures: list[RetrievalFailure] = Field(default_factory=list, max_length=50)
    retrievalProgress: RetrievalProgress | None = None
    proposals: list[ValidatedProposal] = Field(default_factory=list, max_length=50)
    # No execution permission is created at this stage.
    executionAuthorized: Literal[False] = False

    @field_validator("executionAuthorized", mode="before")
    @classmethod
    def no_execution_authority(cls, value):
        if value is not False:
            raise ValueError("G3 never grants execution authorization")
        return value

    @model_validator(mode="after")
    def verify_chain(self):
        mentions = {m.mentionId: m for m in self.intent.semanticMentions}
        _unique((d.mentionId for d in self.discoveryResults), "discovery mention ID")
        if any(d.mentionId not in mentions or d.originalMention != mentions[d.mentionId].text
               or d.expectedEntityTypes != mentions[d.mentionId].expectedEntityTypes for d in self.discoveryResults):
            raise ValueError("discovery must reference its original semantic mention")
        if self.retrievalProgress is not None and self.retrievalProgress.completedCount != len(self.retrievals):
            raise ValueError("record must retain all completed retrieval decisions")
        _unique([m.mentionId for m in self.matches] + [r.mentionId for r in self.pendingMatchReviews], "matched/pending mention ID")
        if any(r.mentionId not in mentions for r in self.pendingMatchReviews):
            raise ValueError("pending semantic review must reference an original mention")
        _unique((r.retrievalId for r in self.retrievals), "retrieval ID")
        _unique((f.decision.retrievalId for f in self.retrievalFailures), "failed retrieval ID")
        decisions = {r.retrievalId: r for r in self.retrievals}
        if any(decisions.get(f.decision.retrievalId) != f.decision for f in self.retrievalFailures):
            raise ValueError("retained retrieval failure must reference its original decision")
        _unique((p.proposal.proposalId for p in self.proposals), "proposal ID")
        matched = {m.mentionId: m for m in self.matches}
        for m in self.matches:
            original = mentions.get(m.mentionId)
            if original is None or m.originalMention != original.text or set(m.expectedEntityTypes) != set(original.expectedEntityTypes):
                raise ValueError("match must reference its original semantic mention")
        for r in self.retrievals:
            if any(mid not in matched or matched[mid].matchStatus in ("UNMATCHED", "CONFLICT") for mid in r.mentionIds):
                raise ValueError("retrieval must reference retained matching results")
        graph_ids = {r.analysisSubgraphId for r in self.retrievals if r.analysisSubgraphId is not None}
        for p in self.proposals:
            if any(e.analysisSubgraphId not in graph_ids for e in p.verifiedEvidence):
                raise ValueError("verified proposal evidence must reference a recorded retrieval")
            if any(e.analysisSubgraphId not in graph_ids for c in p.claimVerifications for e in c.evidence):
                raise ValueError("verified claim evidence must reference a recorded retrieval")
            if any(g.analysisSubgraphId not in graph_ids for g in p.graphStatuses):
                raise ValueError("proposal graph status must reference a recorded retrieval")
        return self


# Minimal dependency contracts for subsequent modules; these are not stubs that
# invoke a provider. Actual candidate generation, G2 calls and durable storage
# remain E2-E6 responsibilities.
class MatchingPort(Protocol):
    def match(self, intent: AnalysisIntent) -> list[CandidateDiscoveryResult]: ...


class ResolutionPort(Protocol):
    def resolve(self, intent: AnalysisIntent, suggestions: list[MatchSuggestion], *,
                reviewed_mention_ids: list[Identifier] | None = None) -> ResolutionBatch: ...


class RetrievalPort(Protocol):
    def retrieve(self, intent: AnalysisIntent, suggestions: list[MatchSuggestion] | None = None, *,
                 reviewed_mention_ids: list[Identifier] | None = None,
                 offset: int = 0, limit: int = 6) -> SemanticRetrievalBatch: ...


class ProposalValidationPort(Protocol):
    def validate(self, record: AnalysisRecord, proposals: list[AnalysisProposal]) -> list[ValidatedProposal]: ...


class DecisionEvidenceStore(Protocol):
    def save(self, record: AnalysisRecord, snapshots: list[RetrievedKnowledge] | None = None) -> None: ...
    def load(self, analysis_id: str, revision: int | None = None) -> AnalysisRecord | None: ...
    def history(self, analysis_id: str) -> list[dict[str, JsonValue]]: ...
    def load_graph(self, analysis_id: str, revision: int, graph_id: str) -> dict[str, JsonValue]: ...
