"""G3-E3: resolve candidate identities and constraints without authorizing work.

Lexical candidates and mapping sources are reconstructed from the ontology by
the service; an LLM cannot submit a resolved match or a provenance record.
Field hints are checked verbatim against the catalogue. Their semantic
interpretation remains a candidate, not independently verified business truth.
"""
from __future__ import annotations

import re

from .entity_matching import EntityMatchingService
from .intent import IntentService
from .models import (AnalysisIntent, EntityMatchResult, MatchCandidate, MatchSuggestion,
                     PendingMatchReview, ResolutionBatch, SeedRef, SuggestionDecision,
                     ValidationCheck, validate_contract)


# Declared indicator/rule ID patterns and the existing domain/spec ID convention.
# This is a conservative guard against replacing an explicitly requested ID
# with a different entity, not a business path or an alias dictionary.
_ID_TOKEN = re.compile(r"(?:D[0-9]{2}|IND_[0-9]{3}|SPEC_IND_[0-9]{3}_[A-Z0-9_]+|BR-DRAFT-[0-9]{3})\Z")
_SEED_TYPES = ("BusinessDomain", "IndicatorConcept", "IndicatorSpecification", "BusinessRule")
_ID_FIELDS = {"BusinessDomain": "domainId", "IndicatorConcept": "indicatorId",
              "IndicatorSpecification": "specificationId", "BusinessRule": "ruleId"}
_NAME_FIELDS = {"BusinessDomain": "domainName", "IndicatorConcept": "indicatorName",
                "IndicatorSpecification": "indicatorName", "BusinessRule": "indicatorName"}

# Exact, untimed context labels for already present schema values. These do not
# resolve relative dates or assume that a month key means current-month flow.
_PERIOD_LABELS = {"本月": "CURRENT_MONTH", "本月发生额": "CURRENT_MONTH", "当月": "CURRENT_MONTH",
                  "上月": "CURRENT_MONTH", "上个月": "CURRENT_MONTH", "本年累计": "YEAR_TO_DATE",
                  "年初至今": "YEAR_TO_DATE", "年度考核": "ANNUAL_ASSESSMENT"}
_PURPOSE_LABELS = {"年度考核": "ASSESSMENT", "考核口径": "ASSESSMENT", "经营绩效考核": "ASSESSMENT",
                   "收入构成": "REVENUE_COMPOSITION", "收入构成口径": "REVENUE_COMPOSITION"}
_ORG_LABELS = {"分公司": "BRANCH", "营业部": "BUSINESS_DEPARTMENT"}


def _check(name, status, reason):
    return ValidationCheck(checkType=name, status=status, reason=reason)


class ResolutionService:
    def __init__(self, ontology, matching_service: EntityMatchingService | None = None):
        self.matching = matching_service or EntityMatchingService(ontology)
        if self.matching.ontology is not ontology:
            raise ValueError("matching and resolution must share the same ontology snapshot")
        self.intent_service = IntentService()
        self.period_types = {r["periodType"] for r in ontology.entities["IndicatorSpecification"].values()}
        self.purpose_types = {r["specificationType"] for r in ontology.entities["IndicatorSpecification"].values()}
        self.scenarios = {r["businessScenario"] for r in ontology.entities["IndicatorSpecification"].values()}

    def _id_identity(self, mention):
        if mention.origin != "EXPLICIT":
            return False, None
        found = [SeedRef(entityType=kind, entityId=mention.text) for kind in _SEED_TYPES
                 if self._known_id(kind, mention.text)]
        if len(found) > 1:
            # An ID reused across types cannot safely resolve on the ID alone.
            return True, None
        return bool(found) or bool(_ID_TOKEN.fullmatch(mention.text)), found[0] if found else None

    def _known_id(self, kind, text):
        # get_entry requires a normalized, space-free ID; arbitrary user phrases
        # are not IDs and must not be passed to that contract.
        if not text or any(c.isspace() for c in text) or len(text) > 128:
            return False
        return self.matching.get_entry({"entityType": kind, "entityId": text}) is not None

    def _field_text(self, entry, field):
        key = entry.entity.entityType
        if field in ("entityId", "entity.entityId", _ID_FIELDS[key]):
            return entry.entity.entityId
        if field in ("entityName", _NAME_FIELDS[key]):
            return entry.entityName
        if field == "entityStatus":
            return entry.entityStatus
        field = field.removeprefix("attributes.")
        value = entry.attributes.get(field)
        return value if isinstance(value, str) else None

    def _check_suggestion(self, mention, suggestion, lexical, exact_id, id_target):
        ref = suggestion.target
        entry = self.matching.get_entry(ref)
        if entry is None:
            return None, SuggestionDecision(suggestion=suggestion, decision="EXCLUDE", code="UNKNOWN_ENTITY",
                                           reason="建议引用的实体不存在于已加载本体")
        if ref.entityType not in mention.expectedEntityTypes:
            return None, SuggestionDecision(suggestion=suggestion, decision="EXCLUDE", code="TYPE_MISMATCH",
                                           reason="实体类型不在该语义片段的预期范围内")
        if exact_id and (id_target is None or ref.key() != id_target.key()):
            return None, SuggestionDecision(suggestion=suggestion, decision="EXCLUDE", code="EXPLICIT_ID_MISMATCH",
                                           reason="不能用其他实体替代用户明确指定的ID")
        for hint in suggestion.evidenceHints:
            text = self._field_text(entry, hint.field)
            if not isinstance(text, str) or hint.text not in text:
                return None, SuggestionDecision(suggestion=suggestion, decision="EXCLUDE", code="INVALID_FIELD_HINT",
                                               reason=f"所引文字与实体的真实字段 {hint.field} 不一致")
        if ref.key() in lexical:
            # Retain the original service-derived field evidence, not the LLM
            # reason. A valid lexical candidate survives a rejected suggestion.
            candidate = lexical[ref.key()]
        elif not suggestion.evidenceHints:
            return None, SuggestionDecision(suggestion=suggestion, decision="EXCLUDE", code="MISSING_FIELD_HINT",
                                           reason="语义推荐必须引用候选实体的真实名称或知识字段片段")
        else:
            hint = suggestion.evidenceHints[0]
            candidate = MatchCandidate(entity=ref, entityName=entry.entityName, entityStatus=entry.entityStatus,
                                       matchType="SEMANTIC_MATCH", matchedField=hint.field, matchedText=hint.text,
                                       sources=self.matching.sources_for(ref), decision="RETAIN",
                                       decisionReason="LLM提出语义推荐；已验证引用字段存在，但语义解释尚未确认",
                                       validationChecks=[_check("ENTITY_EXISTENCE", "PASS", "真实本体实体"),
                                                         _check("FIELD_HINT", "PASS", "引用文字确实存在于目录字段"),
                                                         _check("SEMANTIC_APPLICABILITY", "NEEDS_CONFIRMATION", "语义关联仍为待确认建议")])
        return candidate, SuggestionDecision(suggestion=suggestion, decision="RETAIN", code="CANDIDATE_RETAINED",
                                             reason="保留真实实体及候选推荐理由；不视为用户确认")

    def _context_condition(self, intent, field, mapper):
        contexts = [c for c in intent.contextMentions if c.field == field]
        if not contexts:
            return None, None
        explicit = [c.text for c in contexts if c.origin == "EXPLICIT"]
        if not explicit:
            return None, "仅存在推断或未确定条件，不作为排除依据"
        values = [mapper(value) for value in explicit]
        if any(v is None for v in values) or len(set(values)) != 1:
            return None, "显式条件尚不能唯一转换为业务口径，需澄清"
        return values[0], None

    def _period(self, value):
        if value in self.period_types and value != "UNCONFIRMED":
            return value
        return _PERIOD_LABELS.get(value)

    def _purpose(self, value):
        if value in self.purpose_types:
            return ("specificationType", value)
        if value in self.scenarios:
            return ("businessScenario", value)
        label = _PURPOSE_LABELS.get(value)
        return ("specificationType", label) if label else None

    def _org_level(self, value):
        # A user-specified machine-readable level may be incompatible with all
        # available specifications. It must not be silently changed.
        return _ORG_LABELS.get(value) or (value if re.fullmatch(r"[A-Z][A-Z_]*", value) else None)

    def _scope(self, value):
        # Only an exact registered domain ID or name creates an explicit domain
        # filter. An inferred match or generic data scope never becomes one.
        domains = self.matching.ontology.entities["BusinessDomain"]
        exact = [i for i, r in domains.items() if value == i or value == r["domainName"]]
        return exact[0] if len(exact) == 1 else None

    def _spec_checks(self, intent, entry):
        attrs = entry.attributes
        checks = []
        if attrs.get("periodType") == "UNCONFIRMED":
            checks.append(_check("SPEC_PERIOD_STATUS", "NEEDS_CONFIRMATION", "本体规格的期间类型尚未确认"))
        period, error = self._context_condition(intent, "targetPeriod", self._period)
        if error:
            checks.append(_check("CONTEXT_PERIOD", "NEEDS_CONFIRMATION", error))
        elif period is not None:
            actual = attrs.get("periodType")
            granularity = attrs.get("timeGranularity")
            if actual == period:
                status = "PASS"
            elif period == "CURRENT_MONTH" and granularity == "ANNUAL":
                status = "FAIL"
            else:
                status = "NEEDS_CONFIRMATION" if actual in (None, "UNCONFIRMED") else "FAIL"
            checks.append(_check("CONTEXT_PERIOD", status, f"需求期间={period}，规格期间={actual}，粒度={granularity}"))
        purpose, error = self._context_condition(intent, "purpose", self._purpose)
        if error:
            checks.append(_check("CONTEXT_PURPOSE", "NEEDS_CONFIRMATION", error))
        elif purpose is not None:
            field, expected = purpose
            actual = attrs.get(field)
            status = "PASS" if actual == expected else ("NEEDS_CONFIRMATION" if actual is None else "FAIL")
            checks.append(_check("CONTEXT_PURPOSE", status, f"需求{field}={expected}，实际={actual}"))
        level, error = self._context_condition(intent, "organizationLevel", self._org_level)
        if error:
            checks.append(_check("CONTEXT_ORGANIZATION_LEVEL", "NEEDS_CONFIRMATION", error))
        elif level is not None:
            scope = attrs.get("organizationScope")
            levels = scope.get("levels") if isinstance(scope, dict) else None
            status = "NEEDS_CONFIRMATION" if not isinstance(levels, list) or not levels else ("PASS" if level in levels else "FAIL")
            checks.append(_check("CONTEXT_ORGANIZATION_LEVEL", status, f"需求机构层级={level}，规格允许={levels}"))
        return checks

    def _scope_check(self, intent, entry):
        domain, error = self._context_condition(intent, "scope", self._scope)
        if error:
            return _check("CONTEXT_DOMAIN_SCOPE", "NEEDS_CONFIRMATION", error)
        if domain is None:
            return None
        if entry.entity.entityType == "BusinessDomain":
            domain_ids = [entry.entity.entityId]
        else:
            owner = entry if entry.entity.entityType == "IndicatorConcept" else self.matching.get_entry(
                {"entityType": "IndicatorConcept", "entityId": entry.attributes["indicatorId"]})
            memberships = owner.attributes.get("domains", []) if owner else []
            domain_ids = [item["domainId"] for item in memberships]
        status = "NEEDS_CONFIRMATION" if not domain_ids else ("PASS" if domain in domain_ids else "FAIL")
        return _check("CONTEXT_DOMAIN_SCOPE", status, f"显式领域范围={domain}，已登记主次归属={domain_ids}")

    def _context_checks(self, intent, entry):
        checks = []
        if entry.entity.entityType == "IndicatorSpecification":
            checks.extend(self._spec_checks(intent, entry))
        elif entry.entity.entityType == "BusinessRule" and any(c.field in ("targetPeriod", "purpose", "organizationLevel") for c in intent.contextMentions):
            spec_ids = entry.attributes.get("applicableSpecificationIds", [])
            specs = [self.matching.get_entry({"entityType": "IndicatorSpecification", "entityId": sid}) for sid in spec_ids]
            statuses = []
            for spec in specs:
                local = self._spec_checks(intent, spec) if spec is not None else []
                statuses.append("NEEDS_CONFIRMATION" if spec is None else "FAIL" if any(c.status == "FAIL" for c in local)
                                else "NEEDS_CONFIRMATION" if any(c.status != "PASS" for c in local) else "PASS")
            status = "PASS" if "PASS" in statuses else "FAIL" if statuses and all(s == "FAIL" for s in statuses) else "NEEDS_CONFIRMATION"
            checks.append(_check("RULE_SPEC_COMPATIBILITY", status, f"已登记规则适用规格校验：{list(zip(spec_ids, statuses))}"))
        scope_check = self._scope_check(intent, entry)
        if scope_check is not None:
            checks.append(scope_check)
        return checks

    def _evaluate(self, intent, mention, candidate, identity_key, exact_id, identity_missing):
        key = candidate.entity.key()
        entry = self.matching.get_entry(candidate.entity)
        checks = [c for c in candidate.validationChecks if c.checkType != "SEMANTIC_APPLICABILITY"]
        # Only explicit exact name/ID can resolve identity without additional
        # semantic inference. A guessed exact name is still a candidate.
        exact_explicit = mention.origin == "EXPLICIT" and candidate.matchType in ("EXACT_ID", "EXACT_NAME")
        checks.append(_check("SEMANTIC_APPLICABILITY", "PASS" if exact_explicit else "NEEDS_CONFIRMATION",
                             "显式术语精确匹配实体身份" if exact_explicit else "词面或LLM语义候选未获澄清确认"))
        if identity_missing or (identity_key is not None and identity_key != key):
            checks.append(_check("EXPLICIT_IDENTITY_CONSTRAINT", "FAIL", "存在明确实体身份约束，不能采用其他候选代替"))
        checks.extend(self._context_checks(intent, entry))
        failed = [c for c in checks if c.status == "FAIL"]
        data = candidate.model_dump()
        data.update(validationChecks=[c.model_dump() for c in checks], decision="EXCLUDE" if failed else "RETAIN",
                    decisionReason="；".join(c.reason for c in failed)[:2048] if failed else "保留真实候选；匹配状态仅表示知识定位，不代表用户确认或执行授权")
        return MatchCandidate.model_validate(data)

    def _resolve_mention(self, intent, mention, suggestions, reviewed):
        discovery = self.matching.discover(mention)
        lexical = {c.entity.key(): c for c in discovery.lexicalCandidates}
        candidates = dict(lexical)
        exact_id, id_target = self._id_identity(mention)
        identity_key = None
        identity_missing = False
        if exact_id:
            identity_key = id_target.key() if id_target else None
            identity_missing = id_target is None or id_target.entityType not in mention.expectedEntityTypes
        elif mention.origin == "EXPLICIT" and not discovery.lexicalTruncated:
            precise = [c for c in lexical.values() if c.matchType == "EXACT_NAME"]
            if len(precise) == 1:
                identity_key = precise[0].entity.key()
        suggestion_decisions = []
        for suggestion in suggestions:
            candidate, decision = self._check_suggestion(mention, suggestion, lexical, exact_id, id_target)
            if candidate is not None:
                candidates.setdefault(candidate.entity.key(), candidate)
            suggestion_decisions.append(decision)
        if len(candidates) > 300:
            raise ValueError("candidate limit exceeded; narrow the mention before resolution")
        ordered = list(candidates.values())
        evaluated = [self._evaluate(intent, mention, c, identity_key, exact_id, identity_missing) for c in ordered]
        evaluated_by_key = {c.entity.key(): c for c in evaluated}
        # Reconcile suggestion status with actual context and explicit-identity
        # checks, while retaining rejected suggestions separately from entities.
        decisions = []
        for d in suggestion_decisions:
            if d.decision == "RETAIN" and evaluated_by_key[d.suggestion.target.key()].decision == "EXCLUDE":
                decisions.append(SuggestionDecision(suggestion=d.suggestion, decision="EXCLUDE", code="CONTEXT_OR_IDENTITY_CONFLICT",
                                                    reason=evaluated_by_key[d.suggestion.target.key()].decisionReason))
            else:
                decisions.append(d)
        retained = [c for c in evaluated if c.decision == "RETAIN"]
        pending = []
        if discovery.lexicalTruncated:
            pending.append("词面候选检索存在截断，需要缩小范围")
        if len(retained) > 1:
            pending.append("存在多个仍然适用的候选实体")
        for c in retained:
            for check in c.validationChecks:
                if check.status != "PASS":
                    label = f"{c.entity.entityId}:{check.checkType}"
                    if label not in pending and len(pending) < 50:
                        pending.append(label)
        if len(retained) > 1:
            state, reason = "AMBIGUOUS", "多个真实候选仍可成立，保留歧义供知识召回及澄清"
        elif len(retained) == 1:
            state = "RESOLVED" if not pending else "CANDIDATE"
            reason = "已明确当前实体身份及适用条件" if state == "RESOLVED" else "保留候选，尚有语义或条件需要确认"
        elif exact_id and identity_missing:
            state = "UNMATCHED" if id_target is None else "CONFLICT"
            reason = "用户指定的实体ID未登记" if id_target is None else "用户指定实体的类型与预期类型冲突"
        elif evaluated:
            state, reason = "CONFLICT", "真实候选均与明确的身份或业务条件冲突"
        elif discovery.discoveryStatus == "NEEDS_SEMANTIC_REVIEW" and not reviewed:
            return PendingMatchReview(mentionId=mention.mentionId, reason="词面未命中且语义候选尚未获得有效依据；保留待审核状态而非认定知识缺失", suggestionDecisions=decisions)
        else:
            state, reason = "UNMATCHED", "在当前候选范围及已提供的语义建议中未获得可保留匹配，不代表企业不存在相关知识"
        return EntityMatchResult(mentionId=mention.mentionId, originalMention=mention.text,
                                 expectedEntityTypes=mention.expectedEntityTypes, candidates=evaluated,
                                 matchStatus=state, unresolvedItems=pending, decisionReason=reason,
                                 suggestionDecisions=decisions)

    def resolve(self, intent: AnalysisIntent | dict, suggestions: list[MatchSuggestion | dict] | None = None,
                *, reviewed_mention_ids: list[str] | None = None) -> ResolutionBatch:
        prepared = self.intent_service.prepare(intent).intent
        suggestions = [] if suggestions is None else suggestions
        reviewed_mention_ids = [] if reviewed_mention_ids is None else reviewed_mention_ids
        if not isinstance(suggestions, list) or len(suggestions) > 300:
            raise ValueError("suggestions must be a list of at most 300 entries")
        mentions = {m.mentionId: m for m in prepared.semanticMentions}
        if (not isinstance(reviewed_mention_ids, list) or any(not isinstance(i, str) or i not in mentions for i in reviewed_mention_ids)
                or len(set(reviewed_mention_ids)) != len(reviewed_mention_ids)):
            raise ValueError("reviewed mention IDs must be unique, known semantic mentions")
        groups = {mid: [] for mid in mentions}
        seen = set()
        for raw in suggestions:
            suggestion = validate_contract(MatchSuggestion, raw)
            key = suggestion.mentionId, suggestion.target.key()
            if suggestion.mentionId not in mentions or key in seen:
                raise ValueError("unknown mention or duplicate suggestion target")
            seen.add(key)
            groups[suggestion.mentionId].append(suggestion)
        matches, pending = [], []
        for mention in prepared.semanticMentions:
            outcome = self._resolve_mention(prepared, mention, groups[mention.mentionId], mention.mentionId in reviewed_mention_ids)
            (pending if isinstance(outcome, PendingMatchReview) else matches).append(outcome)
        return ResolutionBatch(matches=matches, pendingReviews=pending)
