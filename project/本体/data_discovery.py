"""D4.1 candidate discovery only; no graph traversal, SQL, or authorization.

The caller supplies business facts derived from G2/G3. Ontology references
are retained but NOT verified against the evidence store in this prototype.
User/LLM terms and hints are hypotheses, never confirmed bindings.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import json
from pathlib import Path
import re
import unicodedata
from tidb_source import schema_digest


PROFILE_PATH = Path(__file__).with_name("data_semantic_profiles.json")
NUMERIC = {"decimal", "numeric", "float", "double", "int", "integer", "smallint", "bigint", "tinyint", "mediumint"}
TEMPORAL = {"date", "datetime", "timestamp", "time", "year"}
TEXT = {"varchar", "char", "text", "tinytext", "mediumtext", "longtext", "enum"}
TYPE_GROUPS = {"NUMERIC": NUMERIC, "TEMPORAL": TEMPORAL, "TEXT": TEXT}


def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", s).casefold())


def _text(s, name):
    if not isinstance(s, str) or not s.strip() or len(s) > 1024:
        raise ValueError(f"Invalid {name}")


@dataclass(frozen=True)
class FieldHint:
    tableName: str
    fieldName: str
    reason: str

    def __post_init__(self):
        for key in ("tableName", "fieldName", "reason"):
            _text(getattr(self, key), key)


@dataclass(frozen=True)
class RequiredFact:
    factId: str
    terms: tuple[str, ...]
    expectedType: str = "ANY"
    required: bool = True
    hints: tuple[FieldHint, ...] = ()

    def __post_init__(self):
        _text(self.factId, "factId")
        if not isinstance(self.terms, tuple) or not 1 <= len(self.terms) <= 16:
            raise ValueError("terms must be a tuple of 1..16 strings")
        for term in self.terms:
            _text(term, "term")
            if not _norm(term):
                raise ValueError("empty normalized term")
        if self.expectedType not in {*TYPE_GROUPS, "ANY"} or type(self.required) is not bool:
            raise ValueError("invalid fact type or required flag")
        if not isinstance(self.hints, tuple) or len(self.hints) > 16 or not all(isinstance(h, FieldHint) for h in self.hints):
            raise ValueError("invalid hints")


@dataclass(frozen=True)
class DataRequirement:
    requirementId: str
    analysisRef: str
    businessConcepts: tuple[str, ...]
    requiredFacts: tuple[RequiredFact, ...]
    subjectScope: str
    timeScope: str
    requiredGrain: str
    semanticConstraints: tuple[str, ...] = ()
    ontologyEvidenceRefs: tuple[str, ...] = ()

    def __post_init__(self):
        for key in ("requirementId", "analysisRef", "subjectScope", "timeScope", "requiredGrain"):
            _text(getattr(self, key), key)
        if not isinstance(self.requiredFacts, tuple) or not 1 <= len(self.requiredFacts) <= 24 or not all(isinstance(x, RequiredFact) for x in self.requiredFacts):
            raise ValueError("requiredFacts must contain 1..24 RequiredFact objects")
        ids = [f.factId for f in self.requiredFacts]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate fact IDs")
        for key in ("businessConcepts", "semanticConstraints", "ontologyEvidenceRefs"):
            values = getattr(self, key)
            if not isinstance(values, tuple) or len(values) > 32:
                raise ValueError(f"invalid {key}")
            for value in values:
                _text(value, key)


def load_profiles(path=PROFILE_PATH):
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if config.get("schemaVersion") != "1.0.0":
        raise ValueError("unsupported profile schema")
    profiles = {}
    for p in config["profiles"]:
        for key in ("resourceRef", "businessName", "businessMeaning", "recordGrain", "version"):
            _text(p[key], key)
        name = p["resourceRef"]
        if name in profiles:
            raise ValueError("duplicate resourceRef")
        for key in ("businessObjects", "semanticTerms", "dataConstraints"):
            if not isinstance(p.get(key, []), list):
                raise ValueError(f"invalid {key}")
            for value in p.get(key, []):
                _text(value, key)
        for col, labels in p.get("fieldAnnotations", {}).items():
            _text(col, "column")
            if not isinstance(labels, list):
                raise ValueError("invalid field labels")
            for value in labels:
                _text(value, "field label")
        profiles[name] = p
    return profiles


def _matches(terms, labels):
    evidence = []
    for term in terms:
        a = _norm(term)
        for source, label in labels:
            b = _norm(label)
            if a and b and (a == b or (min(len(a), len(b)) >= 2 and (a in b or b in a))):
                item = {"term": term, "matchedText": label, "source": source,
                        "matchType": "EXACT_NORMALIZED" if a == b else "TEXT_OVERLAP"}
                if item not in evidence:
                    evidence.append(item)
    return evidence


@dataclass(frozen=True)
class DataMatchResult:
    requirement: dict
    schemaVersionRef: str
    schemaOrigin: str
    candidates: list[dict] = field(default_factory=list)
    unresolvedIssues: list[dict] = field(default_factory=list)
    truncated: bool = False
    ontologyEvidenceStatus: str = "UNVERIFIED_CALLER_REFERENCES"
    confirmationStatus: str = "CANDIDATE_ONLY"
    executionAuthorized: bool = False
    businessRowsAccessed: bool = False


def discover(requirement: DataRequirement, snapshot: dict, profiles=None, *, limit=12) -> DataMatchResult:
    if not isinstance(requirement, DataRequirement) or type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("invalid discovery request")
    if snapshot.get("schemaVersionRef") != schema_digest(snapshot):
        raise ValueError("schema snapshot digest mismatch")
    profiles = load_profiles() if profiles is None else profiles
    terms = tuple(dict.fromkeys((*requirement.businessConcepts, *(t for f in requirement.requiredFacts for t in f.terms))))
    issues, candidates = [], []
    live_names = set()
    for table in snapshot["tables"]:
        name = table["tableName"]
        if name in live_names:
            raise ValueError("duplicate table in schema")
        live_names.add(name)
        cols = {c["name"]: c for c in table["fields"]}
        if len(cols) != len(table["fields"]):
            raise ValueError("duplicate field in schema")
        profile = profiles.get(name, {})
        annotations = profile.get("fieldAnnotations", {})
        for absent in sorted(set(annotations) - set(cols)):
            issues.append({"code":"PROFILE_FIELD_NOT_IN_SCHEMA","tableName":name,"fieldName":absent})
        labels = [("TABLE_NAME", name), ("TABLE_COMMENT", table.get("comment", ""))]
        for key in ("businessName", "businessMeaning", "recordGrain"):
            if profile.get(key): labels.append(("PROFILE_" + key, profile[key]))
        for key in ("businessObjects", "semanticTerms"):
            labels.extend(("PROFILE_" + key, text) for text in profile.get(key, []))
        for col in cols.values():
            labels += [("SCHEMA_FIELD", col["name"]), ("SCHEMA_COMMENT", col.get("comment", ""))]
            labels += [("PROFILE_FIELD_ANNOTATION", text) for text in annotations.get(col["name"], [])]
        table_evidence = _matches(terms, labels)
        fact_results, compatible_count, required_count = [], 0, 0
        has_hint = False
        for fact in requirement.requiredFacts:
            options = []
            if fact.required: required_count += 1
            for hint in fact.hints:
                if hint.tableName == name and hint.fieldName not in cols:
                    issues.append({"code":"HINT_FIELD_NOT_IN_SCHEMA","tableName":name,"fieldName":hint.fieldName,"factId":fact.factId})
            for col in cols.values():
                cl = [("FIELD_NAME", col["name"]), ("FIELD_COMMENT", col.get("comment", ""))]
                cl += [("PROFILE_FIELD_ANNOTATION", text) for text in annotations.get(col["name"], [])]
                ev = _matches(fact.terms, cl)
                for hint in fact.hints:
                    if (hint.tableName, hint.fieldName) == (name, col["name"]):
                        has_hint = True
                        ev.append({"source":"UNVERIFIED_CALLER_HINT","matchedText":hint.reason,"matchType":"HYPOTHESIS"})
                if not ev: continue
                compatible = fact.expectedType == "ANY" or col["dataType"].lower() in TYPE_GROUPS[fact.expectedType]
                options.append({"fieldName":col["name"],"dataType":col["dataType"],"typeCheck":"PASS" if compatible else "FAIL","evidence":ev})
            valid = [o for o in options if o["typeCheck"] == "PASS"]
            if fact.required and valid: compatible_count += 1
            state = "MISSING" if not valid else "AMBIGUOUS" if len(valid) > 1 else "CANDIDATE"
            fact_results.append({"factId":fact.factId,"required":fact.required,"status":state,"options":options})
        if not (table_evidence or has_hint): continue
        status = "PARTIAL" if compatible_count < required_count else "CANDIDATE_FIELDS_PRESENT"
        candidates.append({"resourceRef":name,"physicalLocator":{"database":snapshot["database"],"table":name},
            "profileVersion":profile.get("version"),"recordGrain":profile.get("recordGrain"),
            "tableEvidence":table_evidence,"fieldMatches":fact_results,"structuralCoverage":status,
            "granularityCheck":"NOT_CHECKED","caliberCheck":"NOT_CHECKED","confirmationStatus":"CANDIDATE_ONLY",
            "constraints":profile.get("dataConstraints", []),"_coverage":compatible_count})
    for name in sorted(set(profiles)-live_names):
        issues.append({"code":"PROFILE_TABLE_NOT_IN_SCHEMA","tableName":name})
    for fact in requirement.requiredFacts:
        for hint in fact.hints:
            if hint.tableName not in live_names:
                issues.append({"code":"HINT_TABLE_NOT_IN_SCHEMA","tableName":hint.tableName,"factId":fact.factId})
        if fact.required and not any(m["factId"] == fact.factId and m["status"] != "MISSING" for c in candidates for m in c["fieldMatches"]):
            issues.append({"code":"REQUIRED_FACT_NO_COMPATIBLE_CANDIDATE","factId":fact.factId})
    # Rank by the observable number of required facts with a type-compatible candidate.
    # This is not semantic confidence, and ties do not auto-select anything.
    candidates.sort(key=lambda c:(-c["_coverage"],c["resourceRef"]))
    for c in candidates: c.pop("_coverage")
    if not candidates: issues.append({"code":"NO_CANDIDATE_TABLE"})
    return DataMatchResult(asdict(requirement),snapshot["schemaVersionRef"],snapshot.get("origin","UNKNOWN"),
        candidates[:limit],issues,len(candidates)>limit)
