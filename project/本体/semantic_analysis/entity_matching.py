"""G3-E2: deterministic candidate discovery from the existing ontology snapshot.

This module does not decide final matches, infer synonyms, traverse the graph,
or call a data provider. When lexical discovery misses, an actual, paginated
catalogue is available for a later LLM recommendation / E3 resolution.
"""
from __future__ import annotations

from copy import deepcopy
from unicodedata import normalize

from .intent import IntentService
from .models import (AnalysisIntent, CandidateCatalog, CandidateDiscoveryResult,
                     CatalogEntry, MappingSource, MatchCandidate, SeedRef,
                     SemanticMention, ValidationCheck, validate_contract)


# Schema-backed fields, not domain-specific business paths or a synonym list.
_ENTITY_FIELDS = {
    "BusinessDomain": ("domainId", "domainName", "status", ("domainDefinition",)),
    "IndicatorConcept": ("indicatorId", "indicatorName", "lifecycleStatus", ("indicatorType", "lifecycleNote")),
    "IndicatorSpecification": ("specificationId", "indicatorName", None, (
        "indicatorId", "specificationType", "businessScenario", "organizationScope",
        "timeGranularity", "periodType", "updateFrequency")),
    "BusinessRule": ("ruleId", "indicatorName", "ruleStatus", (
        "indicatorId", "applicableSpecificationIds", "ruleCategory", "sourceRuleCategory",
        "ruleContent", "ruleEffect")),
}

_DEFINITION_FIELDS = {
    "BusinessDomain": ("domainDefinition",),
    "IndicatorConcept": (),
    "IndicatorSpecification": ("businessScenario",),
    "BusinessRule": ("ruleContent", "sourceRuleCategory", "ruleEffect"),
}

_RANK = {"EXACT_ID": 0, "EXACT_NAME": 1, "KEYWORD_MATCH": 2, "DEFINITION_MATCH": 3}


def _normalized(text: str) -> str:
    # Mechanical normalization only; no business-language substitution.
    return normalize("NFKC", text).casefold()


class EntityMatchingService:
    MAX_LEXICAL_RESULTS = 300
    DEFAULT_CATALOG_LIMIT = 100

    def __init__(self, ontology):
        self.ontology = ontology
        self.intent_service = IntentService()
        # Reuse existing indicator search/directory, including primary/secondary
        # membership data. Avoid a second graph query implementation.
        indicator_directory = ontology.find_indicators("")
        indicator_domains = {row["indicatorId"]: deepcopy(row["domains"]) for row in indicator_directory}
        self._entries = {}
        self._sources = {}
        for kind, (id_field, name_field, status_field, fields) in _ENTITY_FIELDS.items():
            if kind not in ontology.entities:
                raise ValueError(f"Ontology missing expected entity collection: {kind}")
            for entity_id, row in ontology.entities[kind].items():
                if row.get(id_field) != entity_id:
                    raise ValueError(f"Ontology entity identity mismatch: {kind}/{entity_id}")
                attrs = {key: deepcopy(row[key]) for key in fields if key in row}
                if kind == "IndicatorConcept":
                    if entity_id not in indicator_domains:
                        raise ValueError(f"Existing indicator directory omitted {entity_id}")
                    attrs["domains"] = indicator_domains[entity_id]
                    # Not a second registry: expose the existing BELONGS_TO attribute
                    # as a flat, verbatim field for optional I5 semantic suggestions.
                    for membership in attrs["domains"]:
                        reason = membership.get("assignmentReason")
                        if isinstance(reason,str) and reason:
                            attrs["membershipReason_"+membership["domainId"]] = reason
                key = (kind, entity_id)
                entry = CatalogEntry(entity=SeedRef(entityType=kind, entityId=entity_id),
                                     entityName=row[name_field], attributes=attrs,
                                     entityStatus=row.get(status_field) if status_field else None)
                # Fail closed on missing mapping provenance; do not make up a
                # file path or accept sources supplied by the LLM.
                raw_sources = ontology.entity_sources.get(key)
                if not raw_sources:
                    raise ValueError(f"Missing ontology mapping provenance: {kind}/{entity_id}")
                self._sources[key] = [MappingSource.model_validate(s) for s in raw_sources]
                self._entries[key] = entry

    def _eligible(self, mention: SemanticMention) -> list[CatalogEntry]:
        # Candidate type is a semantic constraint, not a domain restriction or
        # authorization. Domain disambiguation belongs to E3.
        sort_key = lambda entry: (mention.expectedEntityTypes.index(entry.entity.entityType), entry.entity.entityId)
        return sorted((entry for entry in self._entries.values()
                       if entry.entity.entityType in mention.expectedEntityTypes), key=sort_key)

    def catalog_page(self, mention: SemanticMention | dict, *, offset: int = 0,
                     limit: int = DEFAULT_CATALOG_LIMIT) -> CandidateCatalog:
        mention = validate_contract(SemanticMention, mention)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("catalogue offset must be nonnegative and limit must be 1..100")
        eligible = self._eligible(mention)
        total = len(eligible)
        if offset > total:
            raise ValueError("catalogue offset exceeds eligible entity count")
        end = min(offset + limit, total)
        return CandidateCatalog(mentionId=mention.mentionId,
                                entries=[e.model_copy(deep=True) for e in eligible[offset:end]],
                                total=total, offset=offset, limit=limit,
                                nextOffset=end if end < total else None,
                                coverage="COMPLETE" if offset == 0 and end == total else "PAGINATED")

    def get_entry(self, target: SeedRef | dict) -> CatalogEntry | None:
        """E3 can independently validate an LLM's selected registered identity."""
        ref = validate_contract(SeedRef, target)
        item = self._entries.get(ref.key())
        return item.model_copy(deep=True) if item is not None else None

    def sources_for(self, target: SeedRef | dict) -> list[MappingSource]:
        """Read actual G1 mapping sources, never sources claimed in a suggestion."""
        ref = validate_contract(SeedRef, target)
        return [s.model_copy(deep=True) for s in self._sources.get(ref.key(), [])]

    def _indicator_hits(self, text: str) -> set[str]:
        hits = self.ontology.find_indicators(keyword=text)
        return {row["indicatorId"] for row in hits}

    def _lexical_match(self, entry: CatalogEntry, text: str, indicator_hits: set[str]):
        kind, entity_id = entry.entity.key()
        id_field, name_field, _, _ = _ENTITY_FIELDS[kind]
        name = entry.entityName
        needle = _normalized(text)
        if text == entity_id:
            return "EXACT_ID", id_field, entity_id
        if needle == _normalized(name):
            return "EXACT_NAME", name_field, name
        # Existing indicator search is the source of ordinary keyword hits.
        # NFKC may additionally expose a mechanical spelling variation that the
        # existing casefold-only tool does not recognize; record it as keyword,
        # not an exact identity or a registered synonym.
        if kind != "IndicatorConcept" or entity_id in indicator_hits or normalize("NFKC", text) != text or normalize("NFKC", name) != name:
            if needle in _normalized(name):
                return "KEYWORD_MATCH", name_field, name
            if needle in _normalized(entity_id):
                return "KEYWORD_MATCH", id_field, entity_id
        for field in _DEFINITION_FIELDS[kind]:
            content = entry.attributes.get(field)
            if isinstance(content, str) and needle in _normalized(content):
                return "DEFINITION_MATCH", field, content
        return None

    def _candidate(self, entry: CatalogEntry, match) -> MatchCandidate:
        match_type, field, value = match
        reasons = {
            "EXACT_ID": "原始语义文字与已登记实体ID一致；候选身份待E3最终校验。",
            "EXACT_NAME": "经NFKC及大小写机械归一化后与已登记名称一致；不等同于用户确认。",
            "KEYWORD_MATCH": "语义片段命中实际名称或ID文字；不推断业务同义关系。",
            "DEFINITION_MATCH": "语义片段出现在实际业务定义、场景或规则内容中；仍需语义确认。",
        }
        return MatchCandidate(entity=entry.entity.model_copy(deep=True), entityName=entry.entityName,
                              entityStatus=entry.entityStatus, matchType=match_type, matchedField=field,
                              matchedText=value, sources=self.sources_for(entry.entity), decision="RETAIN",
                              decisionReason=reasons[match_type], validationChecks=[
                                  ValidationCheck(checkType="ENTITY_EXISTENCE", status="PASS", reason="存在于已加载本体快照"),
                                  ValidationCheck(checkType="LEXICAL_EVIDENCE", status="PASS", reason=f"真实字段 {field} 命中"),
                                  ValidationCheck(checkType="SEMANTIC_APPLICABILITY", status="NEEDS_CONFIRMATION",
                                                  reason="由后续匹配校验结合用户上下文确定")])

    def discover(self, mention: SemanticMention | dict, *, catalog_limit: int = DEFAULT_CATALOG_LIMIT) -> CandidateDiscoveryResult:
        mention = validate_contract(SemanticMention, mention)
        # Validate bounds even when precise matches allow omission of a catalogue.
        if type(catalog_limit) is not int or not 1 <= catalog_limit <= 100:
            raise ValueError("catalogue limit must be 1..100")
        eligible = self._eligible(mention)
        hits = self._indicator_hits(mention.text) if "IndicatorConcept" in mention.expectedEntityTypes else set()
        candidates = []
        for entry in eligible:
            match = self._lexical_match(entry, mention.text, hits)
            if match is not None:
                candidates.append(self._candidate(entry, match))
        candidates.sort(key=lambda c: (_RANK[c.matchType], c.entity.entityType, c.entity.entityId))
        total = len(candidates)
        candidates = candidates[:self.MAX_LEXICAL_RESULTS]
        # Skip copying an entire catalogue only when a single precise result
        # already exists. A caller may still request catalogue pages explicitly.
        compact = total == 1 and candidates[0].matchType in ("EXACT_ID", "EXACT_NAME")
        catalog = None if compact else self.catalog_page(mention, limit=catalog_limit)
        if candidates:
            status = "LEXICAL_CANDIDATES"
            reason = "已获取词面候选；结果均未完成语义及上下文确认。"
        elif eligible:
            status = "NEEDS_SEMANTIC_REVIEW"
            reason = "未命中词面，但存在真实实体目录；交由LLM语义建议及E3验证，不直接判定知识缺失。"
        else:
            status = "NO_ELIGIBLE_ENTITIES"
            reason = "本体在指定实体类型内无可提供的候选实体。"
        return CandidateDiscoveryResult(mentionId=mention.mentionId, originalMention=mention.text,
                                        expectedEntityTypes=list(mention.expectedEntityTypes), lexicalCandidates=candidates,
                                        lexicalTotal=total, lexicalTruncated=total > len(candidates),
                                        discoveryStatus=status, catalog=catalog, decisionReason=reason)

    def match(self, intent: AnalysisIntent | dict, *, catalog_limit: int = DEFAULT_CATALOG_LIMIT) -> list[CandidateDiscoveryResult]:
        prepared = self.intent_service.prepare(intent)
        return [self.discover(mention, catalog_limit=catalog_limit) for mention in prepared.intent.semanticMentions]
