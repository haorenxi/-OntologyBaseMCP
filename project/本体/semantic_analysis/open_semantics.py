"""I5: bounded semantic hints and evidence-backed cross-domain views.
No new edges, synonyms, data access, or causal claims. Existing G3/G2 remain authoritative.
"""
from collections import defaultdict
from typing import Literal
from pydantic import Field, model_validator
from .models import Contract, Identifier, ShortText
from .entity_matching import _normalized
from .evidence import EvidenceError

class SemanticCuesRequest(Contract):
    action: Literal["SEMANTIC_CUES"]
    analysisId: Identifier
    expectedRevision: int = Field(ge=1)
    mentionId: Identifier
    cues: list[ShortText] = Field(min_length=1,max_length=8)
    offset: int = Field(default=0,ge=0)
    limit: int = Field(default=8,ge=1,le=30)
    @model_validator(mode="after")
    def check_cues(self):
        if any(len(x.strip())<2 for x in self.cues) or len({_normalized(x.strip()) for x in self.cues})!=len(self.cues):
            raise ValueError("Provide unique meaningful cues, at least two characters")
        return self

class RelationOverviewRequest(Contract):
    action: Literal["RELATION_OVERVIEW"]
    analysisId: Identifier
    revision: int = Field(ge=1)
    domainIds: list[Identifier] = Field(default_factory=list,max_length=10)
    section: Literal["domains","bridges","relations"] = "bridges"
    offset: int = Field(default=0,ge=0)
    limit: int = Field(default=12,ge=1,le=30)
    @model_validator(mode="after")
    def unique_domains(self):
        if len(set(self.domainIds))!=len(self.domainIds):raise ValueError("Duplicate domain IDs")
        return self

def page(items,req):
    if req.offset>len(items):raise EvidenceError("Offset exceeds available evidence")
    end=min(req.offset+req.limit,len(items))
    return {"items":items[req.offset:end],"total":len(items),"offset":req.offset,"nextOffset":end if end<len(items) else None}

def semantic_cues(matching,record,req):
    mention=next((m for m in record.intent.semanticMentions if m.mentionId==req.mentionId),None)
    if mention is None:raise EvidenceError("Mention not in analysis")
    # Hints are model-provided phrases, never synonyms or confirmed matches.
    items=[]
    for entry in matching._eligible(mention):
        fields={"entityName":entry.entityName, **{k:v for k,v in entry.attributes.items() if isinstance(v,str) and (k in ("domainDefinition","businessScenario","ruleContent","ruleEffect","lifecycleNote") or k.startswith("membershipReason_"))}}
        hits=[];matched=set()
        for field,value in fields.items():
            terms=[c for c in req.cues if _normalized(c.strip()) in _normalized(value)]
            if terms:
                hits.append({"field":field,"text":value,"matchedCues":terms})
                matched.update(terms)
        if hits:
            items.append({"entity":entry.entity.model_dump(mode="json"),"entityName":entry.entityName,"matchedCueCount":len(matched),"fieldEvidence":hits,"matchStatus":"SEMANTIC_HINT_ONLY"})
    items.sort(key=lambda i:(-i["matchedCueCount"], not any(h["field"]=="entityName" for h in i["fieldEvidence"]),i["entity"]["entityType"],i["entity"]["entityId"]))
    return {"analysisId":record.analysisId,"revision":record.revision,"mentionId":req.mentionId,"originalMention":mention.text,"scope":"CURRENT_ONTOLOGY_HINTS_NOT_HISTORICAL_MATCH","data":page(items,req),"notice":"Use verbatim field/text as existing MatchSuggestion evidenceHints; retain original question. No automatic equivalence, no stored match.","businessRowsAccessed":False,"executionAuthorized":False}

def relation_overview(store,record,req):
    # Load only archived G2 graphs belonging to this precise G3 revision.
    graphs={};nodes={};relations={}
    for d in record.retrievals:
        gid=d.analysisSubgraphId
        if not gid or gid in graphs:continue
        g=store.load_graph(record.analysisId,record.revision,gid);graphs[gid]=g
        for n in g["nodes"]:
            nodes[(n["entityType"],n["entityId"])]=n["summary"]
        for e in g["edges"]:
            key=e["edgeId"]
            if key not in relations:
                relations[key]={"analysisSubgraphId":gid,**{k:e[k] for k in ("edgeId","relationType","from","to","attributes")}}
    available={k[1] for k in nodes if k[0]=="BusinessDomain"}
    if not set(req.domainIds)<=available:raise EvidenceError("Domain not in archived graphs; retrieve it through G3 first")
    selected=set(req.domainIds) or available
    by_domain=defaultdict(list);by_indicator=defaultdict(list)
    for e in relations.values():
        if e["relationType"]!="BELONGS_TO" or e["from"]["entityType"]!="IndicatorConcept" or e["to"]["entityType"]!="BusinessDomain":continue
        iid=e["from"]["entityId"];did=e["to"]["entityId"]
        if did in selected:
            by_domain[did].append(e);by_indicator[iid].append(e)
    def name(kind,id):
        return nodes.get((kind,id),{}).get("indicatorName" if kind=="IndicatorConcept" else "domainName",id)
    def indicator(iid,edges):
        return {"indicatorId":iid,"indicatorName":name("IndicatorConcept",iid),"membershipEvidence":sorted(edges,key=lambda e:(e["to"]["entityId"],e["edgeId"]))}
    if req.section=="domains":
        # Flat membership rows, paginated, never claim full coverage.
        items=[{"domainId":did,"domainName":name("BusinessDomain",did),**indicator(e["from"]["entityId"],[e])} for did in sorted(selected) for e in sorted(by_domain[did],key=lambda e:(e["attributes"].get("role")!="primary",e["from"]["entityId"]))]
    elif req.section=="bridges":
        items=[indicator(iid,edges) for iid,edges in sorted(by_indicator.items()) if len({e["to"]["entityId"] for e in edges})>=2]
    else:
        # Only actual non-membership relationships incident on selected-domain
        # indicators, including paths to specifications. Not a causal inference.
        ids=set(by_indicator)
        items=[e for e in sorted(relations.values(),key=lambda e:e["edgeId"]) if e["relationType"]!="BELONGS_TO" and any(e[k]["entityType"]=="IndicatorConcept" and e[k]["entityId"] in ids for k in ("from","to"))]
    return {"analysisId":record.analysisId,"revision":record.revision,"section":req.section,"domainIds":sorted(selected),"graphCount":len(graphs),"coverage":"ARCHIVED_SUBGRAPHS_ONLY","truncatedGraphs":[gid for gid,g in graphs.items() if g["coverage"]["retrievalCoverage"]!="COMPLETE"],"data":page(items,req),"notice":"Shared membership is a structural analysis clue only, not a formula, causation, or scoring weight. No result does not prove absence in full ontology.","businessRowsAccessed":False,"executionAuthorized":False}
