"""Read-only validation knowledge catalogue, reusing the formal mapping loader.

Applicability is a three-valued check over caller-supplied structured signals.
It is not a judgement of answer correctness or an execution authorisation.
"""
from __future__ import annotations
from pathlib import Path
from copy import deepcopy
import argparse
import hashlib
import json
import sys
from mapping_loader import MappingLoader, MappingError

MODULE = "本体/validation_ontology/"
DEFAULT_ROOT = Path(__file__).resolve().parents[2]

def truth_any(keys, signals):
    if not keys or any(signals.get(k) is True for k in keys):
        return "APPLICABLE"
    if all(signals.get(k) is False for k in keys):
        return "NOT_APPLICABLE"
    return "NEEDS_CONTEXT"

class ValidationCatalog:
    def __init__(self, project_root=DEFAULT_ROOT):
        self.root = Path(project_root).resolve()
        loader = MappingLoader(self.root)
        self.model = loader.read(MODULE + "entity_types.json")
        self.registry = loader.read(MODULE + "validation_knowledge.json")
        self.mapping = loader.read(MODULE + "kg_mapping_spec.json")
        self.graph = loader.load(config=MODULE + "kg_mapping_spec.json")
        self.signals = self.model["signalVocabulary"]
        self._validate(loader)
        # Separate version and content hash; no change to the original graph/version.
        content = [self.model, loader.read(MODULE+"relation_types.json"), self.registry, self.mapping]
        self.version = self.registry["ontologyVersion"]
        self.digest = hashlib.sha256(json.dumps(content,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode("utf8")).hexdigest()

    def _links(self, relation, key, *, reverse=False):
        graph_index = self.graph.reverse if reverse else self.graph.forward
        return graph_index.get((relation,key), [])

    def _validate(self, loader):
        g=self.graph
        # The shared loader validates identities, edge endpoints and property types;
        # additionally reject unmodelled attributes and incomplete rule semantics.
        for kind, rows in g.entities.items():
            properties=self.model["entityTypes"][kind]["properties"]
            for key, row in rows.items():
                if set(row)-set(properties):
                    raise MappingError(f"Undeclared validation attribute: {kind}/{key}")
        bt=loader.read("本体/01_模型定义/entity_types.json")["entityTypes"]
        br={x["name"] for x in loader.read("本体/01_模型定义/relation_types.json")["relations"]}
        for key,row in g.entities["EvidenceRequirement"].items():
            if not set(row["entityTypeRefs"])<=set(bt) or not set(row["relationTypeRefs"])<=br:
                raise MappingError(f"Unknown existing business vocabulary reference: {key}")
            if not self._links("requiresEvidence",key,reverse=True):
                raise MappingError(f"Unconnected evidence requirement: {key}")
        expected=set()
        for rid,row in g.entities["ValidationRule"].items():
            criteria={i for i,_ in self._links("formalizedBy",rid,reverse=True)}
            targets={i for i,_ in self._links("appliesTo",rid)}
            evidence=self._links("requiresEvidence",rid)
            if not(criteria and targets and evidence):
                raise MappingError(f"Rule missing criterion/target/evidence: {rid}")
            if not set(row["applicabilityExpression"]["anyOfSignals"])<=set(self.signals):
                raise MappingError(f"Unknown applicability signal: {rid}")
            if not any(not a["whenAnySignals"] for _,a in evidence):
                raise MappingError(f"Rule needs an unconditional evidence requirement: {rid}")
            for _,a in evidence:
                if not set(a["whenAnySignals"])<=set(self.signals):
                    raise MappingError(f"Unknown evidence applicability signal: {rid}")
            expected.update((t,c) for t in targets for c in criteria)
        actual={(t,c) for t in g.entities["ValidationTargetType"] for c,_ in self._links("evaluatedBy",t)}
        if actual!=expected:
            raise MappingError("evaluatedBy must equal target/criterion pairs induced by rules")
        if any(not self._links("evaluatedBy",t) for t in g.entities["ValidationTargetType"]):
            raise MappingError("Target has no criteria")
        if any(not self._links("formalizedBy",c) for c in g.entities["ValidationCriterion"]):
            raise MappingError("Criterion has no rules")

    def summary(self):
        return {"ontology":"BusinessAnalysisValidationOntology","namespace":self.mapping["namespace"],"version":self.version,"contentHash":self.digest,"status":self.registry["status"],"classCount":len(self.graph.entities),"relationTypeCount":len(self.graph.relations),"individualCounts":{k:len(v) for k,v in self.graph.entities.items()},"relationCount":len(self.graph.relation_sources),"signalVocabulary":deepcopy(self.signals),"businessOntologyModified":False,"validationExecuted":False,"executionAuthorized":False}

    def query(self,target_type_id,signals=None):
        signals={} if signals is None else signals
        if not isinstance(signals,dict) or any(k not in self.signals or (v is not None and type(v) is not bool) for k,v in signals.items()):
            raise ValueError("Signals must be known keys with true/false/null values")
        g=self.graph
        if target_type_id not in g.entities["ValidationTargetType"]:
            raise ValueError(f"Unknown validation target: {target_type_id}")
        criteria=[]; rules=[]
        for cid,_ in sorted(self._links("evaluatedBy",target_type_id)):
            criteria.append(deepcopy(g.entities["ValidationCriterion"][cid]))
        for rid,_ in sorted(self._links("appliesTo",target_type_id,reverse=True)):
            rule=g.entities["ValidationRule"][rid]
            if rule["lifecycleStatus"]!="ACTIVE":continue
            status=truth_any(rule["applicabilityExpression"]["anyOfSignals"],signals)
            es=[]
            for eid,attrs in sorted(self._links("requiresEvidence",rid)):
                es.append({**deepcopy(g.entities["EvidenceRequirement"][eid]),"whenAnySignals":deepcopy(attrs["whenAnySignals"]),"applicability":truth_any(attrs["whenAnySignals"],signals)})
            rules.append({**deepcopy(rule),"applicability":status,"criterionIds":sorted(c for c,_ in self._links("formalizedBy",rid,reverse=True)),"evidenceRequirements":es,"knowledgeSource":deepcopy(g.entity_sources["ValidationRule",rid])})
        return {"ontologyVersion":self.version,"contentHash":self.digest,"target":deepcopy(g.entities["ValidationTargetType"][target_type_id]),"criteria":criteria,"signals":deepcopy(signals),"rules":rules,"meaning":"Applicability only; missing signal means NEEDS_CONTEXT, not FAIL; evidence requirements are not obtained evidence.","validationExecuted":False,"businessRowsAccessed":False,"executionAuthorized":False}

def main():
    parser=argparse.ArgumentParser(description="Validation ontology: list criteria, rules and evidence requirements (read-only)")
    parser.add_argument("--target")
    parser.add_argument("--signal",action="append",default=[],metavar="KEY=true|false|unknown")
    args=parser.parse_args()
    signals={}
    for item in args.signal:
        k,sep,v=item.partition("=")
        if not sep or v not in ("true","false","unknown") or k in signals:parser.error("Use unique --signal KEY=true|false|unknown")
        signals[k]={"true":True,"false":False,"unknown":None}[v]
    if not args.target and signals:parser.error("--signal requires --target")
    try:
        catalog=ValidationCatalog()
        result=catalog.query(args.target,signals) if args.target else catalog.summary()
    except (ValueError,KeyError,OSError) as exc:parser.error(str(exc))
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=="__main__":
    main()
