"""Read-only P2.3.4 structural and ontology integrity validator.
Requires jsonschema. Does NOT persist bindings, change source files, or execute SQL.
"""
from __future__ import annotations
import argparse
import json
from collections import defaultdict
from pathlib import Path
from jsonschema import Draft202012Validator

SCHEMA = Path(__file__).resolve().parents[2] / "指标" / "Schema定义" / "operand_specification_bindings.schema.json"
POLICY = "P2.2-v0.1"

def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

def index_unique(items, key):
    result = {}
    for item in items:
        if item[key] in result:
            raise ValueError(f"Duplicate source {key}: {item[key]}")
        result[item[key]] = item
    return result

def tree_leaves(node, path="ROOT"):
    if "operator" in node:
        for i, child in enumerate(node["operands"], 1):
            yield from tree_leaves(child, f"{path}/{node['operator']}[{i}]")
    else:
        yield path, node

def context_key(record):
    return (record["ownerSpecificationId"], record["expressionId"], record["nodeId"])

def binding_id(key):
    return "OSB__" + "__".join(key)

def failed_constraints(owner, target):
    pairs = (
        ("specificationType", "SPECIFICATION_TYPE"),
        ("businessScenario", "BUSINESS_SCENARIO"),
        ("periodType", "PERIOD_TYPE"),
        ("timeGranularity", "TIME_GRANULARITY"),
    )
    failed = [code for field, code in pairs if owner[field] != target[field]]
    if "UNCONFIRMED" in (owner["periodType"], target["periodType"]):
        failed.append("UNCONFIRMED_PERIOD")
    if not set(owner["organizationScope"]["levels"]) <= set(target["organizationScope"]["levels"]):
        failed.append("ORGANIZATION_COVERAGE")
    return failed

class OntologyContext:
    def __init__(self, root):
        root = Path(root)
        specs = read_json(root / "指标" / "指标业务语义与规则" / "indicator_specifications_v1.4_core.json")
        calculations = read_json(root / "本体" / "计算定义" / "indicator_calculation_expressions.json")
        concepts = read_json(root / "指标" / "01_指标本体与基础元数据" / "indicator_concepts.json")
        # Concept collection is verified against the actual source in self-test.
        self.concepts = index_unique(concepts["indicators"], "indicatorId")
        self.specs = index_unique(specs["specifications"], "specificationId")
        self.expressions = index_unique(calculations["expressions"], "expressionId")
        self.methods = index_unique(calculations["calculationMethods"], "specificationId")
        if set(self.specs) != set(self.methods):
            raise ValueError("Specification and calculation method IDs differ")
        self.by_indicator = defaultdict(list)
        for spec in self.specs.values():
            if spec["indicatorId"] not in self.concepts:
                raise ValueError(f"Unknown indicator for specification {spec['specificationId']}")
            self.by_indicator[spec["indicatorId"]].append(spec)
        self.expected = {}
        self.unresolved_count = 0
        self.input_count = 0
        referenced = defaultdict(set)
        for sid, method in self.methods.items():
            registered = method["expressionIds"] + method["supportingExpressionIds"]
            if len(registered) != len(set(registered)):
                raise ValueError(f"Duplicate expression reference in {sid}")
            for eid in registered:
                expr = self.expressions[eid]
                referenced[eid].add(sid)
                if sid not in expr["applicableSpecificationIds"] or expr["indicatorId"] != self.specs[sid]["indicatorId"]:
                    raise ValueError(f"Expression not applicable: {sid}, {eid}")
                leaves = list(tree_leaves(expr["expressionTree"]))
                nodes = [n["nodeId"] for _, n in leaves if "nodeId" in n]
                if len(nodes) != len(set(nodes)):
                    raise ValueError(f"Duplicate node ID in {eid}")
                actual = {(path, n["nodeId"], n["indicatorId"]) for path, n in leaves if "indicatorId" in n}
                declared = {(path, n["nodeId"], n["indicatorId"]) for path, n in expr["operandPaths"].items()}
                if actual != declared:
                    raise ValueError(f"Expression operandPaths differ from tree: {eid}")
                if {(n["nodeId"], n["unresolvedReferenceId"]) for _, n in leaves if "unresolvedReferenceId" in n} != {(n["nodeId"], n["unresolvedReferenceId"]) for n in expr["unresolvedRefs"]}:
                    raise ValueError(f"Unresolved references differ from tree: {eid}")
                if {(n["nodeId"], n["dataInputId"]) for _, n in leaves if "dataInputId" in n} != {(n["nodeId"], n["dataInputId"]) for n in expr["dataInputRefs"]}:
                    raise ValueError(f"Data input references differ from tree: {eid}")
                for path, node in leaves:
                    if "unresolvedReferenceId" in node:
                        self.unresolved_count += 1
                    if "dataInputId" in node:
                        self.input_count += 1
                    if "indicatorId" not in node:
                        continue
                    if node["indicatorId"] not in self.concepts:
                        raise ValueError(f"Unknown operand indicator: {eid} {node['nodeId']}")
                    key = (sid, eid, node["nodeId"])
                    self.expected[key] = (node["indicatorId"], expr["source"]["draftId"])
        for eid, expr in self.expressions.items():
            if set(expr["applicableSpecificationIds"]) != referenced[eid]:
                raise ValueError(f"Expression applicability differs from method registry: {eid}")

    def evaluate(self, owner_id, indicator_id):
        owner = self.specs[owner_id]
        return [{"specificationId": target["specificationId"],
                 "failedConstraints": failed_constraints(owner, target)}
                for target in sorted(self.by_indicator.get(indicator_id, []), key=lambda s: s["specificationId"])]

    def validate(self, dataset, schema_path=SCHEMA):
        schema = read_json(schema_path)
        Draft202012Validator.check_schema(schema)
        structural = list(Draft202012Validator(schema).iter_errors(dataset))
        if structural:
            return ["SCHEMA " + "/".join(map(str, e.absolute_path)) + ": " + e.message for e in structural]
        errors = []
        seen_ids, seen_keys = set(), set()
        graph = defaultdict(set)
        for r in dataset["bindings"]:
            key = context_key(r)
            bid = r["bindingId"]
            def issue(code, detail=""):
                errors.append(f"{code} {bid}: {detail}")
            if bid in seen_ids:
                issue("DUPLICATE_BINDING_ID")
            if key in seen_keys:
                issue("DUPLICATE_CONTEXT_KEY")
            seen_ids.add(bid)
            seen_keys.add(key)
            if bid != binding_id(key):
                issue("BINDING_ID_MISMATCH", binding_id(key))
            if key not in self.expected:
                issue("INVALID_OPERAND_CONTEXT", str(key))
                continue
            indicator, source = self.expected[key]
            if r["targetIndicatorId"] != indicator:
                issue("TARGET_INDICATOR_MISMATCH", indicator)
            if r["sourceDraftId"] != source:
                issue("SOURCE_DRAFT_MISMATCH", source)
            expected = self.evaluate(key[0], indicator)
            evals = r["candidateEvaluations"]
            ids = [c["specificationId"] for c in evals]
            if len(ids) != len(set(ids)):
                issue("DUPLICATE_CANDIDATE_SPECIFICATION")
            actual_map = {c["specificationId"]: set(c["failedConstraints"]) for c in evals}
            expected_map = {c["specificationId"]: set(c["failedConstraints"]) for c in expected}
            if set(actual_map) != set(expected_map):
                issue("CANDIDATE_COVERAGE_MISMATCH")
            for sid in set(actual_map) & set(expected_map):
                if actual_map[sid] != expected_map[sid]:
                    issue("CANDIDATE_CONSTRAINT_MISMATCH", sid)
            matches = [c["specificationId"] for c in expected if not c["failedConstraints"]]
            expected_status = ("UNIQUE_DIMENSION_MATCH" if len(matches) == 1 else
                               "NO_COMPATIBLE_SPECIFICATION" if not matches else
                               "MULTIPLE_COMPATIBLE_SPECIFICATIONS")
            if r["matchStatus"] != expected_status:
                issue("MATCH_STATUS_MISMATCH", expected_status)
            target = matches[0] if len(matches) == 1 else None
            if r["targetSpecificationId"] != target:
                issue("TARGET_SPECIFICATION_MISMATCH", str(target))
            if target is not None and r["targetSpecificationId"] == target:
                graph[key[0]].add(target)
        missing = set(self.expected) - seen_keys
        extra = seen_keys - set(self.expected)
        if missing:
            errors.append(f"MISSING_OPERAND_CONTEXTS {len(missing)}: {sorted(missing)}")
        if extra:
            errors.append(f"UNEXPECTED_OPERAND_CONTEXTS {len(extra)}: {sorted(extra)}")
        visited, active = set(), set()
        def visit(v):
            if v in active:
                errors.append("DEPENDENCY_CYCLE " + v)
                return
            if v in visited:
                return
            active.add(v)
            for t in graph.get(v, ()):
                visit(t)
            active.remove(v)
            visited.add(v)
        for v in list(graph):
            visit(v)
        return errors

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--bindings", required=True, type=Path)
    parser.add_argument("--schema", default=SCHEMA, type=Path)
    args = parser.parse_args()
    context = OntologyContext(args.project_root)
    dataset = read_json(args.bindings)
    errors = context.validate(dataset, args.schema)
    if errors:
        print("\n".join(errors))
        return 1
    print(f"PASS: {len(dataset['bindings'])} complete operand contexts. Business confirmation evidence is structural only; not independently verified.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
