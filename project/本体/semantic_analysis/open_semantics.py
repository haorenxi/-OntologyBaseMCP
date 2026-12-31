"""I5: bounded semantic hints and evidence-backed cross-domain views.
No new edges, synonyms, data access, or causal claims. Existing G3/G2 remain authoritative.
"""
from collections import defaultdict
import json
from typing import Literal
from pydantic import Field, model_validator
from .models import Contract, Identifier, ShortText, GraphId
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


# I8.2.2: presentation of existing archived edges, not new ontology relations.
# Every row has exactly one genuine edge and its original direction.
ContextGroup = Literal["membership", "specifications", "calculation", "rules", "resources", "other"]
_CONTEXT_GROUPS = {
    "membership": {"BELONGS_TO"},
    "specifications": {"HAS_SPECIFICATION"},
    "calculation": {"USES_EXPRESSION", "USES_INDICATOR", "USES_INPUT", "HAS_OPERAND_BINDING",
                    "BINDS_OPERAND_OF", "TARGETS_SPECIFICATION"},
    "rules": {"APPLIES_TO", "FORMALIZED_BY"},
    "resources": {"BOUND_TO", "HAS_SOURCE_BINDING", "HAS_INDICATOR_RESOURCE_CONTEXT",
                  "HAS_DOMAIN_RESOURCE_CONTEXT", "HAS_SPECIFICATION_RESOURCE_CANDIDATE"},
    "other": set(),
}
_NODE_FIELDS = {
    "BusinessDomain": ("domainName", "domainDefinition", "status"),
    "IndicatorConcept": ("indicatorName", "indicatorType", "lifecycleStatus"),
    "IndicatorSpecification": ("indicatorId", "specificationType", "businessScenario", "periodType",
                               "timeGranularity", "organizationScope", "updateFrequency"),
    "BusinessRule": ("indicatorName", "ruleCategory", "ruleContent", "ruleStatus"),
    "CalculationExpression": ("indicatorId", "sourceExpression", "purpose", "structureStatus"),
    "CalculationDataInput": ("dataInputName", "semanticDefinition", "definitionStatus"),
    "DataSource": ("sourceSystem", "storageType"),
    "SpecificationSourceBinding": ("bindingStatus", "organizationLevel", "source"),
    "OperandSpecificationBinding": ("ownerSpecificationId", "expressionId", "nodeId", "targetIndicatorId",
                                    "targetSpecificationId", "matchStatus", "confirmationStatus"),
}
_EDGE_FIELDS = ("role", "assignmentReason", "path", "nodeId", "confirmationStatus", "resourceBindingId",
                "semanticConstraints", "dataScope", "timeScope", "matchStatus")
def _bytes(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))

class BusinessContextRequest(Contract):
    action: Literal["BUSINESS_CONTEXT"]
    analysisId: Identifier
    revision: int = Field(ge=1)
    graphId: GraphId
    group: Literal["all", "membership", "specifications", "calculation", "rules", "resources", "other"] = "all"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=24, ge=1, le=50)

    @model_validator(mode="after")
    def check_offset(self):
        if self.group == "all" and self.offset:
            raise ValueError("Select one group for pagination")
        return self

def _selected_fields(values, fields, max_bytes=700):
    # Never clip the content of a rule/formula/constraint in the middle.
    # Explicitly list omitted field names; exact values remain in GRAPH_PAGE/OBJECT.
    selected = {}; omitted = []
    for field in fields:
        if field not in values:
            continue
        if _bytes({**selected, field: values[field]}) <= max_bytes:
            selected[field] = values[field]
        else:
            omitted.append(field)
    return selected, omitted

def business_context(graph, *, group="all", offset=0, limit=24):
    """Pure projection of ONE stored G2 snapshot. No graph traversal or fact access."""
    nodes = {(n["entityType"], n["entityId"]): n for n in graph["nodes"]}
    seeds = {k for k,n in nodes.items() if n.get("isSeed")}
    def key(ref):
        return ref["entityType"], ref["entityId"]
    def node_view(k, *, membership=False):
        n = nodes[k]; summary = n["summary"]
        requested = _NODE_FIELDS.get(k[0], ())
        # Domain definitions belong in seed detail or exact node evidence,
        # not duplicated for each membership edge.
        if membership:
            requested = tuple(f for f in requested if f != "domainDefinition")
        fields, omitted = _selected_fields(summary, requested)
        omitted = sorted(set(omitted) | (set(summary) - set(requested)))
        labels = ("domainName", "indicatorName", "dataInputName", "sourceSystem")
        label = next((summary[x] for x in labels if isinstance(summary.get(x),str) and summary[x]), None)
        if label is None and k[0] == "IndicatorSpecification":
            owner = nodes.get(("IndicatorConcept", summary.get("indicatorId")), {})
            label = owner.get("summary", {}).get("indicatorName")
        if not isinstance(label,str) or _bytes(label) > 400:
            label = k[1]
        return {"entityType":k[0],"entityId":k[1],"label":label,"details":fields,"omittedFields":omitted}
    grouped = {g:[] for g in _CONTEXT_GROUPS}
    for e in graph["edges"]:
        name = next((g for g,types in _CONTEXT_GROUPS.items() if e["relationType"] in types), "other")
        grouped[name].append(e)
    def order(e):
        # Preserve seed relevance, then primary membership, then stable IDs.
        return (not any(key(e[k]) in seeds for k in ("from","to")),
                e["relationType"]=="BELONGS_TO" and e["attributes"].get("role")!="primary",
                e["relationType"],key(e["from"]),key(e["to"]),e["edgeId"])
    def row(e):
        attrs, omitted = _selected_fields(e["attributes"], _EDGE_FIELDS)
        return {"edgeId":e["edgeId"],"relationType":e["relationType"],
                "from":node_view(key(e["from"]), membership=e["relationType"]=="BELONGS_TO"),
                "to":node_view(key(e["to"]), membership=e["relationType"]=="BELONGS_TO"),
                "attributes":attrs,"omittedAttributeFields":omitted,
                "otherAttributeFields":sorted(set(e["attributes"])-set(_EDGE_FIELDS))}
    result={}
    for name in (_CONTEXT_GROUPS if group=="all" else (group,)):
        edges=sorted(grouped[name],key=order)
        start=0 if group=="all" else offset
        if start>len(edges):raise EvidenceError("Offset exceeds archived context group")
        items=[]; size=0
        # The default view is bounded independently of G2 coverage.
        budget=12500 if name=="membership" else 6000
        for e in edges[start:start+limit]:
            item=row(e); n=_bytes(item)+1
            if size+n>budget and items:break
            items.append(item);size+=n
        end=start+len(items)
        result[name]={"items":items,"total":len(edges),"offset":start,
                      "returned":len(items),"nextOffset":end if end<len(edges) else None}
    return {"protocolVersion":"I8.2.2-1.0","analysisSubgraphId":graph["analysisSubgraphId"],
            "scope":"ONE_ARCHIVED_CANDIDATE_SUBGRAPH","coverage":graph["coverage"]["retrievalCoverage"],
            "knowledgeIntegrity":graph["knowledgeIntegrity"],
            "gapCodes":sorted({x["code"] for x in graph["knowledgeGaps"]}),
            "reviewWarningCodes":sorted({x["code"] for x in graph["reviewWarnings"]}),
            "seedNodes":[node_view(k) for k in sorted(seeds)],
            "nodeCount":len(nodes),"edgeCount":len(graph["edges"]),
            "groups":result,"viewTruncated":any(g["offset"] or g["nextOffset"] is not None for g in result.values()),
            "businessRowsAccessed":False,"executionAuthorized":False,
            "notice":"仅整理已归档的真实边；归属不是公式或因果，候选来源不是执行授权。"
                     "图截断与视图分页分别标注。未展示字段使用OBJECT或GRAPH_PAGE，跨图桥接使用RELATION_OVERVIEW。"}
