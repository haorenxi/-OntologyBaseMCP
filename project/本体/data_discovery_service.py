"""D4.2 data resource discovery protocol and service.

Imported by the single performance_mcp entry point; no separate server or CLI.
Metadata only, no business record access or execution authority.
"""
from __future__ import annotations

from typing import Literal
from datetime import datetime, timezone
from semantic_analysis.evidence import EvidenceError, _hash, _json
import json
import sqlite3
from pydantic import BaseModel, ConfigDict, Field, model_validator
from resource_binding import AnalysisRef, EntityRef, expand, load_registry, digest
from data_discovery import DataRequirement, RequiredFact, FieldHint, discover, load_profiles
from data_source import discover_live, schema_digest, SourceDiagnosticError, configuration_status
from tidb_source import SourceDiagnosticError as LegacySourceDiagnosticError





class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class HintInput(Contract):
    tableName: str = Field(min_length=1, max_length=128)
    fieldName: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=1024)


class FactInput(Contract):
    factId: str = Field(min_length=1, max_length=128)
    terms: list[str] = Field(min_length=1, max_length=16)
    expectedType: Literal["ANY", "NUMERIC", "TEMPORAL", "TEXT"] = "ANY"
    required: bool = True
    hints: list[HintInput] = Field(default_factory=list, max_length=16)


class RequirementInput(Contract):
    requirementId: str = Field(min_length=1, max_length=128)
    analysisRef: str = Field(min_length=1, max_length=128)
    businessConcepts: list[str] = Field(default_factory=list, max_length=32)
    requiredFacts: list[FactInput] = Field(min_length=1, max_length=24)
    subjectScope: str = Field(min_length=1, max_length=1024)
    timeScope: str = Field(min_length=1, max_length=1024)
    requiredGrain: str = Field(min_length=1, max_length=1024)
    semanticConstraints: list[str] = Field(default_factory=list, max_length=32)
    ontologyEvidenceRefs: list[str] = Field(default_factory=list, max_length=32)

    def to_requirement(self):
        return DataRequirement(self.requirementId,self.analysisRef,tuple(self.businessConcepts),
          tuple(RequiredFact(f.factId,tuple(f.terms),f.expectedType,f.required,
              tuple(FieldHint(h.tableName,h.fieldName,h.reason) for h in f.hints)) for f in self.requiredFacts),
          self.subjectScope,self.timeScope,self.requiredGrain,tuple(self.semanticConstraints),tuple(self.ontologyEvidenceRefs))


class DiscoveryRequest(Contract):
    requirement: RequirementInput | None = None
    candidateLimit: int = Field(default=5, ge=1, le=10)
    analysisRef: AnalysisRef | None = None
    specificationIds: list[str] = Field(default_factory=list, max_length=8)
    factTermHints: dict[str, list[str]] = Field(default_factory=dict, max_length=24)
    retainEvidence: bool = False

    @model_validator(mode="after")
    def mode(self):
        if self.analysisRef:
            if self.requirement or not self.specificationIds or len(set(self.specificationIds)) != len(self.specificationIds):
                raise ValueError("analysis mode requires distinct selected specification IDs, not free-text requirement")
        elif self.specificationIds or self.factTermHints or self.retainEvidence:
            raise ValueError("specifications and hints require analysisRef")
        if any(not k or not 1 <= len(v) <= 8 or any(not t.strip() or len(t)>128 for t in v) for k,v in self.factTermHints.items()):
            raise ValueError("invalid term hints")
        return self


def connection_status():
    return configuration_status()


class DiscoveryService:
    def __init__(self, schema_loader=discover_live):
        self.schema_loader=schema_loader
        self.last_verified=False
        self.last_source_type=None

    def discover_data_resources(self, request: DiscoveryRequest | None = None) -> dict:
        """只读数据源结构发现。无 request 时返回表结构摘要；有 requirement 时依据业务术语查找候选表/字段。
        不读取业务记录、不执行计算、不执行任意SQL、不授予执行权限。LLM提出的术语、关系引用及字段建议仅是候选；
        D4-M4尚未集成G3证据验证或保存。口径、粒度和真实业务数据均待后续校验。"""
        base={"executionAuthorized":False,"businessRowsAccessed":False,"dataScope":"SIMULATION_ONLY",
              "ontologyEvidenceStatus":"UNVERIFIED_CALLER_REFERENCES","evidencePersisted":False}
        self.last_verified=False
        self.last_source_type=None
        try:
            req=DiscoveryRequest.model_validate(request.model_dump() if isinstance(request,DiscoveryRequest) else request or {})
            if req.analysisRef:
                return {**base,"status":"ANALYSIS_CONTEXT_REQUIRED"}
            requirement=req.requirement.to_requirement() if req.requirement else None
        except (ValueError,TypeError):
            return {**base,"status":"INVALID_REQUIREMENT"}
        try:
            snapshot=self.schema_loader()
            if snapshot.get("schemaVersionRef") != schema_digest(snapshot):
                return {**base,"status":"INVALID_SCHEMA_SNAPSHOT"}
            profiles=load_profiles()
            tables={t["tableName"]:t for t in snapshot["tables"]}
            missing=sorted(set(profiles)-set(tables))
            missing_fields=[{"tableName":n,"fieldName":f} for n,p in profiles.items() if n in tables
                         for f in sorted(set(p.get("fieldAnnotations",{}))-{c["name"] for c in tables[n]["fields"]})]
            self.last_verified=snapshot.get("origin")=="LIVE_METADATA"
            self.last_source_type=snapshot.get("sourceType", "UNKNOWN")
            result={**base,"status":"SCHEMA_DISCOVERED","schemaOrigin":snapshot.get("origin","UNKNOWN"),
                    "connectionVerified":self.last_verified,"database":snapshot["database"],
                    "sourceType":self.last_source_type,
                    "tableCount":len(tables),"fieldCount":sum(len(t["fields"]) for t in tables.values()),
                    "schemaVersionRef":snapshot["schemaVersionRef"],
                    "profileCoverage":{"expectedTables":len(profiles),"missingTables":missing,
                                       "missingProfileFields":missing_fields,"unprofiledTables":sorted(set(tables)-set(profiles))},
                    "tables":[{"tableName":n,"businessName":profiles.get(n,{}).get("businessName"),"fieldCount":len(t["fields"])}
                              for n,t in tables.items()]}
            if "connectionDiagnostics" in snapshot:
                result["connectionDiagnostics"]=snapshot["connectionDiagnostics"]
            if requirement is not None:
                matches=discover(requirement,snapshot,profiles,limit=req.candidateLimit)
                # Bound returned evidence; internal candidate engine retains the full in-memory result.
                candidates=[]
                for c in matches.candidates:
                    table_ev=c["tableEvidence"]
                    facts=[]
                    for f in c["fieldMatches"]:
                        options=[]
                        for o in f["options"][:8]:
                            options.append({**o,"evidence":o["evidence"][:4],"evidenceTruncated":len(o["evidence"])>4})
                        facts.append({**f,"options":options,"optionsTruncated":len(f["options"])>8})
                    candidates.append({**c,"tableEvidence":table_ev[:6],"tableEvidenceTruncated":len(table_ev)>6,"fieldMatches":facts})
                result.update(status="CANDIDATES_DISCOVERED",requirementId=requirement.requirementId,
                    analysisRef=requirement.analysisRef,ontologyEvidenceRefs=list(requirement.ontologyEvidenceRefs),
                    candidates=candidates,unresolvedIssues=matches.unresolvedIssues, candidatesTruncated=matches.truncated,
                    confirmationStatus="CANDIDATE_ONLY")
            return result
        except (SourceDiagnosticError, LegacySourceDiagnosticError) as exc:
            self.last_verified=False
            self.last_source_type=None
            d=exc.diagnostics
            return {**base,"status":"SCHEMA_DISCOVERY_FAILED","connectionVerified":False,
                    "sourceType":d.get("sourceType","TIDB_HTTPS" if isinstance(exc,LegacySourceDiagnosticError) else "UNKNOWN"),
                    "missingEnvironmentVariables":d.get("configurationChecks",{}).get("missingEnvironmentVariables",[]),
                    "errorType":d.get("errorType"),"driverErrorCode":d.get("driverErrorCode"),
                    "httpStatus":d.get("httpStatus"),"endpointCode":d.get("endpointCode"),
                    "connectionDiagnostics":d,"message":"请按failedStage定位；未回退到仿真结构。"}
        except Exception as exc:
            # Keep credentials/host/server errors out of MCP messages. Numeric driver error
            # codes can help the operator diagnose connection failures without revealing secrets.
            self.last_verified=False
            self.last_source_type=None
            status=connection_status()
            args=getattr(exc,"args",())
            code=args[0] if args and type(args[0]) is int else None
            return {**base,"status":"SCHEMA_DISCOVERY_FAILED","connectionVerified":False,
                    "sourceType":status.get("sourceType","UNKNOWN"),
                    "missingEnvironmentVariables":status["missingEnvironmentVariables"],
                    "errorType":type(exc).__name__,"driverErrorCode":code,
                    "message":"检查所选数据源的配置、连接及只读授权；未回退到其他数据源或仿真结构。"}



def discover_for_analysis(service, request, ontology, store):
    """I2: archived G3 scope -> current mapped ontology traversal -> candidate metadata.

    Historical target support and current dependency paths are deliberately separate.
    No candidate or caller term is promoted to a confirmed mapping or saved evidence.
    """
    base={"executionAuthorized":False,"businessRowsAccessed":False,"evidencePersisted":False,
          "confirmationStatus":"CANDIDATE_ONLY","dataScope":"SIMULATION_ONLY"}
    service.last_verified=False; service.last_source_type=None
    ref=request.analysisRef
    try:
        record=store.load(ref.analysisId,ref.analysisRevision)
        if record is None or record.analysisId!=ref.analysisId or record.revision!=ref.analysisRevision:
            raise ValueError("missing revision")
        p=next(x for x in record.proposals if x.proposal.proposalId==ref.proposalId)
        if p.evidenceStatus not in ("SUPPORTED","NEEDS_CLARIFICATION") or any(v.status=="FAIL" for v in p.validationChecks):
            raise ValueError("proposal not supported")
        chosen={t.key() for t in p.proposal.targets}; allowed=set(); archived=[]
        for ev in p.verifiedEvidence:
            g=store.load_graph(ref.analysisId,ref.analysisRevision,ev.analysisSubgraphId)
            if g.get("analysisSubgraphId")!=ev.analysisSubgraphId: raise ValueError("snapshot mismatch")
            nodes={(n["entityType"],n["entityId"]) for n in g["nodes"]}
            verified={n.key() for n in ev.nodeRefs}
            if not verified<=nodes or not set(ev.edgeIds)<={e["edgeId"] for e in g["edges"]}: raise ValueError("invalid archived refs")
            for k in chosen & verified:
                if k[0]=="IndicatorSpecification":
                    allowed.add(k[1]); archived.append({"specificationId":k[1],"graphId":ev.analysisSubgraphId,"kind":"VERIFIED_TARGET"})
                if k[0]=="IndicatorConcept":
                    for e in g["edges"]:
                        if e["relationType"]=="HAS_SPECIFICATION" and (e["from"]["entityType"],e["from"]["entityId"])==k and e["to"]["entityType"]=="IndicatorSpecification" and ("IndicatorSpecification",e["to"]["entityId"]) in nodes:
                            sid=e["to"]["entityId"]; allowed.add(sid); archived.append({"specificationId":sid,"graphId":ev.analysisSubgraphId,"kind":"ARCHIVED_SPECIFICATION_EDGE","edgeId":e["edgeId"]})
        if not set(request.specificationIds)<=allowed:
            return {**base,"status":"SPECIFICATION_NOT_SUPPORTED_BY_ARCHIVED_PROPOSAL","allowedSpecificationIds":sorted(allowed)}
    except (ValueError, KeyError, StopIteration, TypeError, AttributeError):
        return {**base,"status":"ANALYSIS_TARGET_EVIDENCE_UNAVAILABLE"}
    origin={"analysisRef":ref.model_dump(),"proposalEvidenceStatus":p.evidenceStatus,
            "ontologyEvidenceStatus":"VERIFIED_ARCHIVED_TARGETS_CURRENT_PATHS","archivedTargetEvidence":[e for e in archived if e["specificationId"] in request.specificationIds]}
    try:
        registry,profiles,resources,version=load_registry(ontology)
        facts=[]; gaps=[]
        for sid in request.specificationIds:
            spec=ontology.entities["IndicatorSpecification"][sid]
            paths,issues=expand(ontology,[EntityRef(entityType="IndicatorSpecification",entityId=sid)])
            gaps.extend({**x,"rootSpecificationId":sid} for x in issues)
            for (typ,eid),path in paths.items():
                entity=ontology.entities[typ][eid]
                if typ=="CalculationDataInput": name=entity["dataInputName"]
                elif typ=="IndicatorSpecification" and entity["valueMethod"] in ("DOCUMENTED_QUERY","QUERY_AGGREGATION"): name=entity["indicatorName"]
                else: continue
                bindings=[b for b in registry.bindings if b.ontologyEntityRef.key()==(typ,eid) and b.bindingPurpose!="CONTEXT_SUPPORT"]
                hints=[]
                for b in bindings:
                    r=resources[b.dataSourceId]
                    for f in r.fieldRoles:
                        if f.role=="MEASURE" and f.fieldName in b.fieldMappings:
                            hints.append({"tableName":r.resourceRef,"fieldName":f.fieldName,"reason":"已登记候选资源关系 "+b.resourceBindingId})
                rules=[]
                for k,_ in ontology.reverse.get(("APPLIES_TO",sid),[]):
                    rule=ontology.entities["BusinessRule"][k]; rules.append({"ruleId":k,"content":rule.get("ruleContent"),"status":rule.get("ruleStatus")})
                fact={"rootSpecificationId":sid,"factId":eid,"entityType":typ,"name":name,"currentOntologyPath":path,"registeredCandidateBindingIds":[b.resourceBindingId for b in bindings],"rootRuleContext":rules,
                      "subjectScopeCandidates":sorted({b.applicableScope.subjectScope for b in bindings}),"recordGrainCandidates":sorted({b.applicableScope.recordGrain for b in bindings}),"timeScope":spec.get("periodType","UNRESOLVED")}
                facts.append((fact,hints))
        if len(facts)>24: return {**base,**origin,"status":"FACT_REQUIREMENT_LIMIT_EXCEEDED","factCount":len(facts),"limit":24}
        if not set(request.factTermHints)<={f["factId"] for f,_ in facts}: return {**base,**origin,"status":"TERM_HINT_OUTSIDE_DERIVED_FACTS"}
        if not facts: return {**base,**origin,"status":"NO_DERIVABLE_FACT_REQUIREMENTS","knowledgeGaps":gaps}
        public_facts=[f for f,_ in facts]
        current_hash=digest({"facts":public_facts,"gaps":gaps,"registryVersion":version})
    except (ValueError,KeyError,TypeError,AttributeError):
        return {**base,**origin,"status":"CURRENT_ONTOLOGY_OR_REGISTRY_INVALID"}
    # One schema snapshot per analysis call. Reuse D4 matching and diagnostics unchanged.
    cached=[]
    def once():
        if not cached: cached.append(service.schema_loader())
        return cached[0]
    local=DiscoveryService(once); results=[]; metadata=None
    for index,(f,hints) in enumerate(facts):
        terms=[f["name"]]+request.factTermHints.get(f["factId"],[])
        req=DiscoveryRequest(requirement=RequirementInput(requirementId=f"I2-{index+1}",analysisRef=ref.analysisId,
            businessConcepts=[f["name"]],requiredFacts=[FactInput(factId=f["factId"],terms=terms,expectedType="NUMERIC" if hints else "ANY",hints=[HintInput(**h) for h in hints[:16]])],
            subjectScope=" / ".join(f["subjectScopeCandidates"]) or "未核验主体",timeScope=f["timeScope"],requiredGrain=" / ".join(f["recordGrainCandidates"]) or "未核验粒度"),candidateLimit=10)
        result=local.discover_data_resources(req)
        service.last_verified=local.last_verified; service.last_source_type=local.last_source_type
        if result["status"]!="CANDIDATES_DISCOVERED":
            # Keep source diagnostic safe and preserve the derived needs even on failure.
            return {**result,**origin,"factRequirements":public_facts,"knowledgeGaps":gaps,"currentPathVersion":current_hash,"registryVersion":version}
        metadata={k:result[k] for k in ("schemaOrigin","connectionVerified","database","sourceType","schemaVersionRef","tableCount","fieldCount")}
        candidates=result["candidates"]
        registered={b.resourceRef for b in registry.bindings if b.resourceBindingId in f["registeredCandidateBindingIds"]}
        for c in candidates:
            scope=profiles.get(c["resourceRef"],{}).get("subjectScope")
            c["registeredCandidate"]=c["resourceRef"] in registered
            c["candidateSubjectScope"]=scope
            c["subjectScopeComparison"]=("CONFLICT_WITH_REGISTERED_CANDIDATE_SCOPE" if scope and f["subjectScopeCandidates"] and scope not in f["subjectScopeCandidates"] else "NOT_CONFIRMED")
        candidates.sort(key=lambda c:(c["subjectScopeComparison"]=="CONFLICT_WITH_REGISTERED_CANDIDATE_SCOPE",not c["registeredCandidate"],c["structuralCoverage"]!="CANDIDATE_FIELDS_PRESENT",c["resourceRef"]))
        results.append({**f,"callerTermHypotheses":request.factTermHints.get(f["factId"],[]),"candidates":candidates[:request.candidateLimit],"unresolvedIssues":result["unresolvedIssues"],"candidatesTruncated":result["candidatesTruncated"] or len(candidates)>request.candidateLimit})
    result={**base,**origin,**metadata,"status":"ANALYSIS_RESOURCE_CANDIDATES","factRequirements":results,"knowledgeGaps":gaps,
            "registryVersion":version,"currentPathVersion":current_hash,"caliberCheck":"NOT_CHECKED","grainCheck":"NOT_CHECKED","executionReady":False}

    if request.retainEvidence:
        try:
            evidence_id=save_resource_evidence(store,request,result)
        except (ValueError,TypeError,sqlite3.Error):
            return {**result,"status":"RESOURCE_EVIDENCE_PERSIST_FAILED"}
        return {**result,"resourceEvidenceId":evidence_id,"evidencePersisted":True}
    return result


def save_resource_evidence(store, request, result):
    """Immutable server-produced candidate snapshot in the existing evidence database."""
    if result.get("status")!="ANALYSIS_RESOURCE_CANDIDATES" or result.get("ontologyEvidenceStatus")!="VERIFIED_ARCHIVED_TARGETS_CURRENT_PATHS" or result.get("analysisRef")!=request.analysisRef.model_dump() or result.get("businessRowsAccessed") is not False or result.get("executionAuthorized") is not False:
        raise EvidenceError("Only verified I2 candidate snapshots may be retained")
    data={"observedAt":datetime.now(timezone.utc).isoformat(),"request":request.model_dump(mode="json"),"result":result}
    raw=_json(data); checksum=_hash(data); identity="resource-evidence:"+checksum
    if len(raw.encode("utf-8"))>4*1024*1024: raise EvidenceError("Resource evidence too large; narrow scope")
    with store._transaction(write=True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS i3_resource_evidence (evidence_id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO i3_resource_evidence VALUES (?,?,?)",(identity,raw,checksum))
    return identity


def load_resource_evidence(store, identity):
    with store._transaction() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='i3_resource_evidence'").fetchone():
            raise EvidenceError("Resource evidence unavailable")
        row=db.execute("SELECT payload,digest FROM i3_resource_evidence WHERE evidence_id=?",(identity,)).fetchone()
        if row is None: raise EvidenceError("Resource evidence unavailable")
        data=json.loads(row["payload"])
        if _hash(data)!=row["digest"] or identity!="resource-evidence:"+row["digest"]: raise EvidenceError("Resource evidence integrity failure")
        req=DiscoveryRequest.model_validate(data["request"]); result=data["result"]
        if not req.analysisRef or not req.retainEvidence or result.get("status")!="ANALYSIS_RESOURCE_CANDIDATES" or result.get("analysisRef")!=req.analysisRef.model_dump(): raise EvidenceError("Invalid retained candidate evidence")
    return data
