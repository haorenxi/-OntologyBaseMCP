"""G3-E2: safely accept LLM semantic decomposition without doing LLM inference."""
from __future__ import annotations

import json
from hashlib import sha256

from .models import AnalysisIntent, PreparedIntent, validate_contract


class IntentService:
    """Validate an externally supplied intent, retaining original wording.

    No automatic date resolution, institution selection, ontology ID inference,
    or external model call. Cline supplies the semantic interpretation; this
    service only checks its transport structure and original-text anchors.
    """

    def prepare(self, value: AnalysisIntent | dict) -> PreparedIntent:
        intent = validate_contract(AnalysisIntent, value)
        canonical = json.dumps(intent.model_dump(mode="json"), ensure_ascii=False,
                               sort_keys=True, separators=(",", ":"), allow_nan=False)
        fingerprint = "intent:" + sha256(canonical.encode("utf-8")).hexdigest()
        return PreparedIntent(intent=intent, intentFingerprint=fingerprint,
                              preparationStatus="READY_FOR_MATCHING" if intent.semanticMentions
                              else "NEEDS_MENTION_CLARIFICATION")
