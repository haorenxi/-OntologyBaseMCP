"""Bounded review-side access to the same registered ontology as the MCP.
No model, database facts, shell, arbitrary filenames, or graph mutations."""
from __future__ import annotations
import hashlib
import json
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entityType: Literal["IndicatorConcept","IndicatorSpecification","BusinessDomain","BusinessRule","CalculationExpression","CalculationDataInput","SpecificationSourceBinding","OperandSpecificationBinding"]
    entityId: Annotated[str, Field(pattern=r"^[A-Za-z0-9_\-]{1,120}$")]
    section: Literal["ENTITY","RULES","SOURCES","RELATIONS"]
    excerpt: Annotated[str, Field(min_length=1,max_length=1000)]

    @model_validator(mode="after")
    def valid_section(self):
        if self.section in ("RULES","SOURCES") and self.entityType not in ("IndicatorConcept","IndicatorSpecification"):
            raise ValueError("RULES/SOURCES require indicator or specification")
        return self

# Intentionally omit technicalQuery, credentials, connectionRef, arbitrary source objects.
FIELDS = {
    "IndicatorConcept": ("indicatorId","indicatorName","indicatorType","lifecycleStatus","lifecycleNote"),
    "IndicatorSpecification": ("specificationId","indicatorId","indicatorName","businessScenario","organizationScope","timeGranularity","periodType","valueMethod"),
    "BusinessDomain": ("domainId","domainName","domainDefinition","status"),
    "BusinessRule": ("ruleId","ruleCategory","ruleContent","ruleStatus","applicableSpecificationIds","parameters"),
    "CalculationExpression": ("expressionId","sourceExpression","purpose","structureStatus","unresolvedRefs"),
    "CalculationDataInput": ("dataInputId","dataInputName","semanticDefinition","sourceBindingStatus"),
    "SpecificationSourceBinding": ("bindingId","bindingStatus","organizationLevel","organizationLevels"),
    "OperandSpecificationBinding": ("bindingId","ownerSpecificationId","targetIndicatorId","targetSpecificationId","matchStatus","confirmationStatus"),
}
MAX_ITEMS=24
MAX_BYTES=12000

def canonical(x):
    return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)

def inspect_requests(requests, ontology=None):
    if len(requests)>4:
        raise ValueError("Too many targeted requests")
    if ontology is None:
        from ontology_mcp import Ontology
        ontology=Ontology()
    from validation_ontology.service import ValidationService, Entity
    o=ontology
    service=ValidationService(o)
    results=[]
    for req in requests:
        req=Request.model_validate(req)
        t,i=req.entityType,req.entityId
        entries=[]; visited=set(); truncated=False
        def add(et,eid,relation=None):
            nonlocal truncated
            k=(et,eid)
            if k in visited or et not in FIELDS: return
            n=o.entities.get(et,{}).get(eid)
            if n is None:return
            if len(entries)>=MAX_ITEMS:
                truncated=True;return
            visited.add(k)
            check=service._check(Entity(
                claimId="review-entity",kind="ENTITY",entity={"entityType":et,"entityId":eid}))
            if check["status"]!="PASS":return
            fields={f:n[f] for f in FIELDS[et] if f in n}
            if et=="SpecificationSourceBinding":
                s=n.get("source",{})
                fields["source"]={k:s[k] for k in ("workbook","sheet","row","reportedSource","organization") if k in s}
            entries.append({"entityType":et,"entityId":eid,"properties":fields,
                            "sources":check["sources"],"relation":relation})
        def links(et,eid,rel,direction):
            schema=o.relations.get(rel)
            if not schema:return []
            if direction=="OUT" and schema["fromType"]!=et:return []
            if direction=="IN" and schema["toType"]!=et:return []
            other=schema["toType"] if direction=="OUT" else schema["fromType"]
            graph=o.forward if direction=="OUT" else o.reverse
            out=[]
            for dest,attrs in graph.get((rel,eid),[]):
                a,b=(eid,dest) if direction=="OUT" else (dest,eid)
                mapped=o.relation_sources.get((rel,a,b,canonical(attrs)),[])
                if mapped:
                    out.append((other,dest,{"type":rel,"from":a,"to":b,"attributes":attrs,"sources":mapped}))
            return out
        add(t,i)
        specs=[(t,i,None)] if t=="IndicatorSpecification" else links(t,i,"HAS_SPECIFICATION","OUT") if t=="IndicatorConcept" else []
        if req.section in ("RULES","SOURCES"):
            for et,eid,rel in specs:
                add(et,eid,rel)
                for a,b,c in links(et,eid,"APPLIES_TO","IN") if req.section=="RULES" else links(et,eid,"HAS_SOURCE_BINDING","OUT"):
                    add(a,b,c)
        elif req.section=="RELATIONS":
            for rel in ("BELONGS_TO","HAS_SPECIFICATION","APPLIES_TO","USES_EXPRESSION","USES_INPUT","USES_INDICATOR","HAS_OPERAND_BINDING","TARGETS_SPECIFICATION","FORMALIZED_BY"):
                for direction in ("OUT","IN"):
                    for a,b,c in links(t,i,rel,direction):add(a,b,c)
        while entries and len(canonical(entries).encode("utf8"))>MAX_BYTES:
            entries.pop();truncated=True
        has_requested = (bool(entries) if req.section=="ENTITY" else
                         any(e["entityType"]=="BusinessRule" for e in entries) if req.section=="RULES" else
                         any(e["entityType"]=="SpecificationSourceBinding" for e in entries) if req.section=="SOURCES" else
                         any(e["relation"] for e in entries))
        status="FOUND" if has_requested else "INSUFFICIENT_EVIDENCE"
        data={"request":req.model_dump(mode="json"),"status":status,"entries":entries,"truncated":truncated,
              "scope":"CURRENT_REGISTERED_ONTOLOGY_ONLY"}
        ref="review-knowledge:"+hashlib.sha256(canonical(data).encode("utf8")).hexdigest()
        results.append({"reference":ref,**data})
    return results
