"""I6.3.2: bounded read-only atomic checks, not a free-text answer judge."""
from __future__ import annotations
import os
import sqlite3
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from pydantic import Field, JsonValue, model_validator
from semantic_analysis.models import Contract, EntityRef, Identifier, ShortText, validate_contract
from semantic_analysis.evidence import SQLiteDecisionEvidenceStore, EvidenceError, _json
from semantic_analysis.conclusion import ConclusionService, ConclusionTraceRequest
from .catalog import ValidationCatalog

VERSION = "I6.3.2-1.0"


class Atomic(Contract):
    claimId: Identifier


class Entity(Atomic):
    kind: Literal["ENTITY"]
    entity: EntityRef


class Property(Atomic):
    kind: Literal["PROPERTY"]
    entity: EntityRef
    propertyName: ShortText
    expectedValue: JsonValue


class Relation(Atomic):
    kind: Literal["RELATION"]
    relationType: Identifier
    fromEntity: EntityRef
    toEntity: EntityRef
    expectedAttributes: dict[ShortText, JsonValue] = Field(default_factory=dict, max_length=20)


class Scope(Atomic):
    kind: Literal["SPEC_SCOPE"]
    leftSpecificationId: Identifier
    rightSpecificationId: Identifier


class Conclusion(Atomic):
    kind: Literal["CONCLUSION_REFERENCE"]
    conclusionId: Identifier
    archivedClaimId: Identifier


class Numeric(Atomic):
    kind: Literal["NUMERIC_RESULT"]
    conclusionId: Identifier
    archivedClaimId: Identifier
    taskId: Identifier
    specificationId: Identifier
    value: ShortText
    unitCode: ShortText
    context: dict[ShortText, JsonValue] = Field(min_length=1, max_length=20)
    dataScope: ShortText

    @model_validator(mode="after")
    def finite(self):
        try:
            if not Decimal(self.value).is_finite():
                raise ValueError("Numeric value must be finite")
        except InvalidOperation as exc:
            raise ValueError("Numeric value must be a decimal string") from exc
        return self


class Causal(Atomic):
    kind: Literal["CAUSAL"]
    assertionMode: Literal["ASSERTED_CAUSE", "HYPOTHESIS"]
    fromEntity: EntityRef
    toEntity: EntityRef


Claim = Annotated[Entity | Property | Relation | Scope | Conclusion | Numeric | Causal, Field(discriminator="kind")]


class ValidationRequest(Contract):
    action: Literal["CATALOG", "GET_RULES", "CHECK"]
    targetTypeId: Identifier | None = None
    signals: dict[ShortText, bool | None] = Field(default_factory=dict, max_length=20)
    claims: list[Claim] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def shape(self):
        if self.action == "CATALOG" and (self.targetTypeId or self.signals or self.claims):
            raise ValueError("CATALOG takes no other fields")
        if self.action == "GET_RULES" and (not self.targetTypeId or self.claims):
            raise ValueError("GET_RULES requires targetTypeId and no claims")
        if self.action == "CHECK" and (not self.targetTypeId or not self.claims):
            raise ValueError("CHECK requires targetTypeId and claims")
        if len({c.claimId for c in self.claims}) != len(self.claims):
            raise ValueError("Duplicate claim ID")
        return self


class ReadOnlyEvidenceStore(SQLiteDecisionEvidenceStore):
    """Reuse existing verified archive readers without their initializing constructor."""
    def __init__(self, path):
        self.path = Path(path).expanduser().absolute()
        if not self.path.is_file():
            raise EvidenceError("Existing evidence database required")
        with self._transaction() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise EvidenceError("Unsupported evidence database version")

    def _transaction(self, *, write=False):
        if write:
            raise EvidenceError("Validation cannot write evidence")
        return super()._transaction(write=False)


def _same(a,b):
    return _json(a) == _json(b)


class ValidationService:
    def __init__(self, ontology, catalog=None, store=None):
        self.ontology = ontology
        self.catalog = catalog or ValidationCatalog()
        self.store = store

    def _archive(self, c):
        store = self.store
        if store is None:
            path = os.environ.get("G3_EVIDENCE_DB", "").strip()
            if not path:
                raise EvidenceError("Historical evidence store not configured")
            store = ReadOnlyEvidenceStore(path)
        # Existing trace revalidates the stored conclusion and its exact G3/G4/G5 references.
        return ConclusionService(store).trace(ConclusionTraceRequest(
            action="CONCLUSION_TRACE", conclusionId=c.conclusionId,
            claimId=c.archivedClaimId, section="summary"))

    def _check(self,c):
        o=self.ontology
        def result(rule,status,reason,**details):
            return {"claimId":c.claimId,"kind":c.kind,"ruleId":rule,"status":status,
                    "reason":reason,**details}
        def node(ref):
            return o.entities.get(ref.entityType,{}).get(ref.entityId)
        if isinstance(c,(Entity,Property)):
            n=node(c.entity)
            rule="V04" if isinstance(c,Property) and c.entity.entityType in ("CalculationExpression","BusinessRule") else "V03"
            if n is None:
                return result(rule,"INSUFFICIENT_EVIDENCE","Entity not registered in current ontology; open-world absence is not a real-world contradiction.")
            sources=o.entity_sources.get(c.entity.key(),[])
            if not sources:
                return result(rule,"INSUFFICIENT_EVIDENCE","No mapped entity provenance")
            if isinstance(c,Entity):
                return result(rule,"PASS","Entity type and identity exist in current registered ontology.",sources=sources)
            if c.propertyName not in n:
                return result(rule,"INSUFFICIENT_EVIDENCE","Property not registered on entity",sources=sources)
            observed=n[c.propertyName]
            return result(rule,"PASS" if _same(observed,c.expectedValue) else "FAIL",
                          "Exact registered property comparison; not verification of official business approval or surrounding prose.",
                          observedValue=observed,sources=sources)
        if isinstance(c,Relation):
            rule="V04" if c.relationType in ("USES_EXPRESSION","APPLIES_TO","FORMALIZED_BY") else "V05"
            r=o.relations.get(c.relationType)
            if r is None:
                return result(rule,"INSUFFICIENT_EVIDENCE","Relation type is not declared in the current ontology")
            if (r["fromType"],r["toType"])!=(c.fromEntity.entityType,c.toEntity.entityType):
                return result(rule,"FAIL","Claimed endpoint types/direction contradict the declared relation signature")
            if node(c.fromEntity) is None or node(c.toEntity) is None:
                return result(rule,"INSUFFICIENT_EVIDENCE","Endpoint not registered")
            edges=[a for end,a in o.forward.get((c.relationType,c.fromEntity.entityId),[]) if end==c.toEntity.entityId]
            if not edges:
                return result(rule,"INSUFFICIENT_EVIDENCE","No registered edge with these endpoints; not proof of real-world absence")
            matches=[a for a in edges if all(k in a and _same(a[k],v) for k,v in c.expectedAttributes.items())]
            if not matches:
                status="FAIL" if any(all(k in a for k in c.expectedAttributes) for a in edges) else "INSUFFICIENT_EVIDENCE"
                return result(rule,status,"Declared edge attributes do not support the assertion",observedAttributes=edges)
            sources=[s for a in matches for s in o.relation_sources.get((c.relationType,c.fromEntity.entityId,c.toEntity.entityId,_json(a)),[])]
            if not sources:
                return result(rule,"INSUFFICIENT_EVIDENCE","Mapped edge provenance unavailable")
            return result(rule,"PASS","Exact registered edge and requested attributes verified; no causality or calculation closure implied.",observedAttributes=matches,sources=sources)
        if isinstance(c,Scope):
            specs=o.entities["IndicatorSpecification"]
            a,b=specs.get(c.leftSpecificationId),specs.get(c.rightSpecificationId)
            if a is None or b is None:
                return result("V09","INSUFFICIENT_EVIDENCE","Missing registered specification")
            fields=("businessScenario","timeGranularity","periodType")
            mismatches={k:[a[k],b[k]] for k in fields if a.get(k) and b.get(k) and "UNCONFIRMED" not in (a[k],b[k]) and a[k]!=b[k]}
            return result("V09","FAIL" if mismatches else "INSUFFICIENT_EVIDENCE",
                          "Different registered scope dimensions prohibit direct same-scope substitution or arithmetic." if mismatches else "No mismatch in checked dimensions; does not establish unit, grain, time-point or operation compatibility.",
                          mismatches=mismatches,checkedFields=list(fields))
        if isinstance(c,Causal):
            return result("V06","INSUFFICIENT_EVIDENCE",
                          "Current ontology associations cannot establish empirical causality. Keep as an explicit hypothesis; independent causal evidence and semantic review are required.",
                          assertionMode=c.assertionMode,semanticReviewRequired=True)
        rule="V12" if isinstance(c,Numeric) else "V11"
        try:
            archive=self._archive(c)
        except (EvidenceError,sqlite3.Error,OSError,ValueError,KeyError):
            return result(rule,"INSUFFICIENT_EVIDENCE","Archived conclusion or verified evidence unavailable/inconsistent")
        archived=archive["claims"][0]
        if isinstance(c,Conclusion):
            return result(rule,"PASS","Exact archived conclusion reference and its evidence associations revalidated; statement meaning/truth not verified.",
                          conclusionId=c.conclusionId,archivedClaimId=c.archivedClaimId,basisStatus=archived["basisStatus"])
        t=archived.get("taskResult")
        if archived["kind"]!="MEASURED" or not t or archived["basisStatus"]!="EXACT_ARCHIVED_TASK_RESULT":
            return result(rule,"INSUFFICIENT_EVIDENCE","Reference is not an evidence-complete measured conclusion")
        fields={"taskId":c.taskId,"specificationId":c.specificationId,"unitCode":c.unitCode,"context":c.context}
        if any(k not in t or t[k] is None for k in fields) or archive.get("dataScope") is None:
            return result(rule,"INSUFFICIENT_EVIDENCE","Archived task lacks required measurement dimensions")
        try:
            observed=Decimal(str(t["value"]))
            if not observed.is_finite():raise InvalidOperation
        except (InvalidOperation,KeyError,ValueError):
            return result(rule,"INSUFFICIENT_EVIDENCE","Archived value is invalid")
        mismatches=[k for k,v in fields.items() if not _same(t[k],v)]
        if observed!=Decimal(c.value):mismatches.append("value")
        if archive["dataScope"]!=c.dataScope:mismatches.append("dataScope")
        return result(rule,"FAIL" if mismatches else "PASS",
                      "Compared exact historical result, unit, full context and data scope; no new execution or business-caliber approval.",
                      mismatches=mismatches,conclusionId=c.conclusionId,archivedClaimId=c.archivedClaimId,
                      observed={"value":str(observed),**{k:t[k] for k in fields},"dataScope":archive["dataScope"]})

    def run(self,request):
        req=validate_contract(ValidationRequest,request)
        if req.action=="CATALOG":return self.catalog.summary()
        if req.action=="GET_RULES":return self.catalog.query(req.targetTypeId,req.signals)
        # Explicit assertions cannot be hidden behind caller-set false signals.
        signals=dict(req.signals)
        for c in req.claims:
            if isinstance(c,(Entity,Property,Relation)):signals["hasKnowledgeClaim"]=True
            if isinstance(c,Relation):signals["hasRelationClaim"]=True
            if (isinstance(c,Property) and c.entity.entityType in ("CalculationExpression","BusinessRule")) or (isinstance(c,Relation) and c.relationType in ("USES_EXPRESSION","APPLIES_TO","FORMALIZED_BY")):
                signals["hasFormulaOrRuleClaim"]=True
            if isinstance(c,Scope):signals["hasScopeOrComparison"]=True
            if isinstance(c,Causal):signals["hasCausalClaim"]=True
            if isinstance(c,Numeric):signals["hasNumericResultClaim"]=True
            if isinstance(c,(Conclusion,Numeric)):signals["hasMaterialConclusion"]=True
        knowledge=self.catalog.query(req.targetTypeId,signals)
        eligible={r["ruleId"]:r for r in knowledge["rules"]}
        checks=[]
        for c in req.claims:
            item=self._check(c)
            if item["ruleId"] not in eligible or eligible[item["ruleId"]]["applicability"]!="APPLICABLE":
                raise ValueError("Claim is outside target type's applicable rules; select an appropriate validation target.")
            checks.append(item)
        # Return only compact per-rule follow-up, never a global answer PASS.
        counts={s:sum(x["status"]==s for x in checks) for s in ("PASS","FAIL","INSUFFICIENT_EVIDENCE")}
        return {"protocolVersion":VERSION,"ontologyVersion":knowledge["ontologyVersion"],"validationKnowledgeHash":knowledge["contentHash"],
                "targetTypeId":req.targetTypeId,"checks":checks,"counts":counts,
                "ruleReview":[{"ruleId":r["ruleId"],"ruleName":r["ruleName"],"validationMethod":r["validationMethod"],"applicability":r["applicability"],
                               "status":"NOT_APPLICABLE" if r["applicability"]=="NOT_APPLICABLE" else "SEMANTIC_REVIEW_REQUIRED" if r["validationMethod"]!="DETERMINISTIC" else "ATOMIC_CHECKS_ONLY" if any(x["ruleId"]==r["ruleId"] for x in checks) else "NOT_CHECKED"}
                              for r in knowledge["rules"]],
                "answerQualityStatus":"NOT_EVALUATED","freeTextVerified":False,"businessRowsAccessed":False,"evidencePersisted":False,
                "calculationPerformed":False,"executionAuthorized":False,
                "notice":"Atomic assertions only. A PASS is not a rule-wide or answer-wide PASS; semantic review and untested requirements remain."}
