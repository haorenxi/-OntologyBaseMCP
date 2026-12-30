"""G3 semantic analysis package. No I/O or ontology mutation on import."""

from .models import (
    AnalysisIntent, AnalysisProposal, AnalysisRecord, CandidateDiscoveryResult, EntityMatchResult,
    EntityRef, GraphEvidenceRef, RetrievalDecision, ValidatedProposal,
    validate_contract,
)
from .intent import IntentService
from .entity_matching import EntityMatchingService
from .resolution import ResolutionService
from .retrieval import RetrievalCoordinator
from .proposal import AnalysisProposalValidator
from .evidence import SQLiteDecisionEvidenceStore, DecisionTraceService, EvidenceError, new_analysis_id

__all__ = [
    "AnalysisIntent", "AnalysisProposal", "AnalysisRecord", "CandidateDiscoveryResult", "EntityMatchResult",
    "EntityRef", "GraphEvidenceRef", "RetrievalDecision", "ValidatedProposal",
    "validate_contract", "IntentService", "EntityMatchingService", "ResolutionService", "RetrievalCoordinator", "AnalysisProposalValidator",
    "SQLiteDecisionEvidenceStore", "DecisionTraceService", "EvidenceError", "new_analysis_id",
]
