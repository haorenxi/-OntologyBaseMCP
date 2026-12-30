"""B2 specification calculation planning and simulation execution. No SQL or MCP registration."""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, asdict
from copy import deepcopy
from pathlib import Path
from decimal import Decimal
from typing import Protocol

from ontology_mcp import Ontology

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "分公司评价"))
from engine.expression_engine import ExpressionEngine
from engine.scoring import EvaluationError, _decimal, load_json

MAX_SPECS = 200
MAX_DEPTH = 32
MONTH_PERIODS = {"CURRENT_MONTH", "YEAR_TO_DATE"}
YEAR_PERIODS = {"ANNUAL_ASSESSMENT", "ANNUAL_AVERAGE", "ANNUAL_NET_CHANGE",
                "ANNUAL_NEW_COUNT", "THREE_YEAR_AVERAGE"}


@dataclass(frozen=True)
class CalculationContext:
    dataset_id: str
    organization_id: str
    organization_level: str
    period_type: str
    period_key: str

    def validate(self):
        if not all(isinstance(v, str) and v.strip() for v in asdict(self).values()):
            raise EvaluationError("计算上下文缺失")
        pattern = (r"[0-9]{4}-(0[1-9]|1[0-2])" if self.period_type in MONTH_PERIODS
                   else r"[0-9]{4}" if self.period_type in YEAR_PERIODS else None)
        if pattern is None or not re.fullmatch(pattern, self.period_key):
            raise EvaluationError("期间类型未确认或期间标识不符合当前仿真契约")


class Facts(Protocol):
    source_name: str
    def specification(self, sid: str, ctx: CalculationContext): ...
    def data_input(self, sid: str, eid: str, node: str, did: str, ctx: CalculationContext): ...


class CalculationEvidenceError(EvaluationError):
    """An actual calculation cannot be reconciled with its validated evidence."""


class SimulationFacts:
    """Explicit test-only facts; context and operand identity must match exactly."""
    source_name = "SIMULATION_FIXTURE"

    def __init__(self, payload):
        if payload.get("scope") != "SIMULATION_ONLY" or payload.get("schema_version") != "1.0":
            raise EvaluationError("只接受显式仿真事实契约")
        self.context = CalculationContext(**payload["context"])
        self.context.validate()
        self.specs, self.inputs = {}, {}
        for record in payload.get("specification_facts", []):
            self._put(self.specs, record["specification_id"], record)
        for record in payload.get("data_input_facts", []):
            key = tuple(record[k] for k in ("owner_specification_id", "expression_id", "node_id", "data_input_id"))
            self._put(self.inputs, key, record)

    @staticmethod
    def _put(target, key, record):
        parts = key if isinstance(key, tuple) else (key,)
        if not all(isinstance(v, str) and v for v in parts) or key in target:
            raise EvaluationError("仿真事实ID无效或重复")
        target[key] = record["value"]

    def _get(self, table, key, ctx):
        if ctx != self.context:
            raise EvaluationError("仿真事实上下文不匹配")
        if key not in table:
            raise EvaluationError(f"缺少精确事实: {key}")
        return _decimal(table[key], "仿真事实")

    def specification(self, sid, ctx):
        return self._get(self.specs, sid, ctx)

    def data_input(self, sid, eid, node, did, ctx):
        return self._get(self.inputs, (sid, eid, node, did), ctx)


class CalculationPlanner:
    def __init__(self, ontology=None):
        self.ontology = ontology if ontology is not None else Ontology()
        self.specs = self.ontology.entities["IndicatorSpecification"]
        self.expressions = self.ontology.entities["CalculationExpression"]
        self.inputs = self.ontology.entities["CalculationDataInput"]
        self.bindings = {}
        for b in self.ontology.entities["OperandSpecificationBinding"].values():
            key = (b["ownerSpecificationId"], b["expressionId"], b["nodeId"])
            if key in self.bindings:
                raise EvaluationError("重复操作数规格绑定")
            self.bindings[key] = b

    def plan(self, specification_id: str, context: CalculationContext):
        context.validate()
        if specification_id not in self.specs:
            raise EvaluationError("未知目标规格")
        steps, ordered, active, issues, warnings = {}, [], set(), [], []
        expr_engine = ExpressionEngine()

        def issue(code, sid, **info):
            issues.append({"code": code, "specification_id": sid, **info})

        def visit(sid, depth):
            if sid in active:
                issue("CYCLE_DETECTED", sid)
                return
            if sid in steps:
                return
            if depth > MAX_DEPTH or len(steps) >= MAX_SPECS:
                issue("PLAN_LIMIT_REACHED", sid)
                return
            spec = self.specs.get(sid)
            if spec is None:
                issue("UNKNOWN_SPECIFICATION", sid)
                return
            step = {"specification_id":sid, "method":None, "expression_id":None,
                    "dependencies":[], "data_inputs":[], "tree":None, "rule_ids":[]}
            steps[sid] = step
            if (context.period_type != spec.get("periodType")
                    or context.organization_level not in spec["organizationScope"]["levels"]):
                issue("CONTEXT_MISMATCH", sid)
                ordered.append(step)
                return
            method = self.ontology.methods[sid]
            step["method"] = method["method"]
            step["rule_ids"] = [rid for rid, _ in self.ontology.reverse["APPLIES_TO",sid]]
            candidates = method["expressionIds"]
            # Supporting, intermediate and target-allocation expressions are never actual-value candidates.
            if len(candidates) > 1:
                issue("MULTIPLE_MAIN_FORMULAS", sid, expression_ids=candidates)
            elif not candidates:
                if method["method"] not in ("DOCUMENTED_QUERY", "QUERY_AGGREGATION"):
                    issue("NO_MAIN_FORMULA", sid)
                else:
                    step["kind"] = "SPECIFICATION_FACT"
            elif method["method"] != "EXPRESSION":
                issue("VALUE_METHOD_CONFLICT", sid)
            else:
                eid = candidates[0]
                step["expression_id"] = eid
                expression = self.expressions.get(eid)
                if (not expression or expression.get("purpose") != "INDICATOR_ACTUAL"
                        or sid not in expression["applicableSpecificationIds"]
                        or expression["indicatorId"] != spec["indicatorId"]):
                    issue("INVALID_MAIN_FORMULA", sid, expression_id=eid)
                else:
                    step["kind"] = "FORMULA"
                    warnings.append({"code":"FORMULA_REVIEW_STATUS", "specification_id":sid,
                        "expression_id":eid,"status":expression.get("source",{}).get("reviewStatus")})
                    active.add(sid)
                    node_ids, counted = set(), [0]
                    input_refs = {(r["nodeId"],r["dataInputId"]) for r in expression["dataInputRefs"]}

                    def translate(node, tree_depth=0):
                        counted[0] += 1
                        if tree_depth > expr_engine.MAX_DEPTH or counted[0] > expr_engine.MAX_NODES:
                            issue("EXPRESSION_LIMIT_REACHED",sid)
                            return None
                        if not isinstance(node,dict):
                            issue("UNSUPPORTED_NODE",sid)
                            return None
                        keys=set(node)
                        if keys == {"operator","operands"}:
                            op, operands = node["operator"],node["operands"]
                            if not isinstance(op,str) or op not in expr_engine.OPERATORS or not isinstance(operands,list):
                                issue("UNSUPPORTED_OPERATOR",sid,expression_id=eid)
                                return None
                            lo,hi,_=expr_engine.OPERATORS[op]
                            if len(operands)<lo or (hi is not None and len(operands)>hi):
                                issue("INVALID_ARITY",sid,expression_id=eid)
                                return None
                            return {"operator":op,"operands":[translate(n,tree_depth+1) for n in operands]}
                        nid=node.get("nodeId")
                        if not isinstance(nid,str) or not nid or nid in node_ids:
                            issue("INVALID_NODE_ID",sid,expression_id=eid)
                            return None
                        node_ids.add(nid)
                        if keys == {"unresolvedReferenceId","nodeId"}:
                            issue("UNRESOLVED_TERM",sid,expression_id=eid,node_id=nid,
                                  unresolved_reference_id=node["unresolvedReferenceId"])
                            return None
                        if keys == {"dataInputId","nodeId"}:
                            did=node["dataInputId"]
                            if not isinstance(did,str) or did not in self.inputs or (nid,did) not in input_refs:
                                issue("INVALID_DATA_INPUT_REFERENCE",sid,expression_id=eid,node_id=nid)
                                return None
                            step["data_inputs"].append({"data_input_id":did,"node_id":nid})
                            return {"input_ref":did,"node_id":nid}
                        if keys != {"indicatorId","nodeId"}:
                            issue("UNSUPPORTED_NODE",sid,expression_id=eid,node_id=nid)
                            return None
                        binding=self.bindings.get((sid,eid,nid))
                        if binding is None:
                            issue("MISSING_OPERAND_BINDING",sid,expression_id=eid,node_id=nid)
                            return None
                        target=binding.get("targetSpecificationId")
                        if binding["matchStatus"]!="UNIQUE_DIMENSION_MATCH" or not target:
                            issue(binding["matchStatus"],sid,expression_id=eid,node_id=nid,
                                  target_indicator_id=node["indicatorId"])
                            return None
                        tspec=self.specs.get(target)
                        dims=("specificationType","businessScenario","periodType","timeGranularity")
                        if (not tspec or binding["targetIndicatorId"]!=node["indicatorId"]
                                or tspec["indicatorId"]!=node["indicatorId"]
                                or any(tspec.get(k)!=spec.get(k) for k in dims)
                                or not set(spec["organizationScope"]["levels"]).issubset(tspec["organizationScope"]["levels"])):
                            issue("INCOMPATIBLE_OPERAND_BINDING",sid,expression_id=eid,node_id=nid)
                            return None
                        step["dependencies"].append({"specification_id":target,"node_id":nid})
                        warnings.append({"code":"BINDING_CONFIRMATION_STATUS","specification_id":sid,
                                         "node_id":nid,"status":binding.get("confirmationStatus")})
                        visit(target,depth+1)
                        return {"spec_ref":target}
                    step["tree"]=translate(expression.get("expressionTree"))
                    if {(r["node_id"],r["data_input_id"]) for r in step["data_inputs"]} != input_refs:
                        issue("DATA_INPUT_REFERENCE_MISMATCH",sid,expression_id=eid)
                    active.remove(sid)
            ordered.append(step)

        visit(specification_id,0)
        return {"root_specification_id":specification_id,"context":asdict(context),
                "scope":"SIMULATION_ONLY","status":"BLOCKED" if issues else "REQUIRES_FACTS",
                "issues":issues,"warnings":warnings,"steps":ordered,
                "business_rules_executed":False,
                "note":"严格公式路径：主公式不由已存事实替代；无主公式节点仅接受精确规格事实。未执行文档SQL或业务规则。"}


class CalculationExecutor:
    def __init__(self, planner=None):
        self.planner = planner or CalculationPlanner()
        self.engine = ExpressionEngine()

    def calculate(self, specification_id, context, facts: Facts, *, simulate_pending=False,
                  validated_plan=None, checkpoint=None):
        # validated_plan is an INTERNAL server-side handoff only, not an MCP argument.
        # G5 pins the independently checked planner output to avoid a second plan.
        context.validate()
        plan=self.planner.plan(specification_id,context) if validated_plan is None else deepcopy(validated_plan)
        if (plan.get('root_specification_id') != specification_id or plan.get('context') != asdict(context)
                or plan.get('scope') != 'SIMULATION_ONLY' or plan.get('business_rules_executed') is not False):
            raise EvaluationError('Validated plan context or scope mismatch')
        notify = checkpoint or (lambda event, payload: None)
        if plan["issues"]:
            return {"status":"BLOCKED","value":None,"plan":plan,"execution_trace":[]}
        if simulate_pending is not True:
            return {"status":"SIMULATION_CONSENT_REQUIRED","value":None,"plan":plan,"execution_trace":[]}
        values, trace = {}, []
        # Read all leaf facts before any arithmetic; no implicit zero or fallback.
        external={}
        missing=[]
        for step in plan["steps"]:
            sid=step["specification_id"]
            if step.get("kind")=="SPECIFICATION_FACT":
                try:
                    external[("SPEC",sid)] = _decimal(facts.specification(sid,context),sid)
                except EvaluationError:
                    missing.append({"kind":"SPECIFICATION_FACT","specification_id":sid})
            for inp in step["data_inputs"]:
                key=("DI",sid,step["expression_id"],inp["node_id"],inp["data_input_id"])
                try:
                    external[key]=_decimal(facts.data_input(*key[1:],context),inp["data_input_id"])
                except EvaluationError:
                    missing.append({"kind":"DATA_INPUT_FACT","specification_id":sid,
                                    "expression_id":step["expression_id"],**inp})
        if missing:
            return {"status":"FACT_INPUT_UNAVAILABLE","value":None,"plan":plan,
                    "unavailable_inputs":missing,"execution_trace":[]}
        for step in plan["steps"]:
            sid=step["specification_id"]
            notify('BEFORE_CALCULATION_STEP', {'specification_id':sid})
            evidence=[]
            try:
                if step["kind"]=="SPECIFICATION_FACT":
                    val=external[("SPEC",sid)]
                else:
                    # The planner appends dependencies in expression-tree traversal
                    # order. Verify each occurrence, including repeated spec refs,
                    # rather than matching a node by target specification alone.
                    remaining=iter(step['dependencies'])
                    def substitute(node,path=()):
                        if "spec_ref" in node:
                            target=node["spec_ref"]
                            dep=next(remaining,None)
                            if dep is None or dep['specification_id']!=target or not dep.get('node_id'):
                                raise CalculationEvidenceError('OPERAND_OCCURRENCE_MISMATCH')
                            val=values[target]
                            evidence.append({"specification_id":target,"value":val,"node_id":dep['node_id'],
                                             "operand_path":list(path)})
                            return {"literal":val}
                        if "input_ref" in node:
                            key=("DI",sid,step["expression_id"],node["node_id"],node["input_ref"])
                            val=external[key]
                            evidence.append({"data_input_id":node["input_ref"],"node_id":node["node_id"],"value":val,
                                             "operand_path":list(path)})
                            return {"literal":val}
                        return {"operator":node["operator"],"operands":[substitute(n,path+(i,)) for i,n in enumerate(node["operands"])]}
                    tree=substitute(step['tree'])
                    if next(remaining,None) is not None:
                        raise CalculationEvidenceError('UNUSED_PLANNED_OPERAND')
                    val=self.engine.evaluate(tree,lambda *_:None)
            except CalculationEvidenceError as e:
                return {"status":"CALCULATION_EVIDENCE_INCOMPLETE","value":None,"plan":plan,
                        "failed_specification_id":sid,"message":str(e),"execution_trace":trace}
            except EvaluationError as e:
                return {"status":"ARITHMETIC_ERROR","value":None,"plan":plan,
                        "failed_specification_id":sid,"message":str(e),"execution_trace":trace}
            values[sid]=val
            trace.append({"specification_id":sid,"kind":step["kind"],"expression_id":step["expression_id"],
                          "operands":evidence,"value":val})
            try:
                notify('CALCULATION_STEP', trace[-1])
            except CalculationEvidenceError as e:
                # Preserve the computed step for audit; it is not a valid result.
                return {"status":"CALCULATION_EVIDENCE_INCOMPLETE","value":None,"plan":plan,
                        "failed_specification_id":sid,"message":str(e),"execution_trace":trace}
        return {"status":("FORMULA_SIMULATION_COMPLETED" if plan["steps"][-1]["kind"]=="FORMULA" else "FACT_SIMULATION_COMPLETED"),"scope":"SIMULATION_ONLY",
                "source":facts.source_name,"value":values[specification_id],"plan":plan,
                "execution_trace":trace,"business_rules_executed":False,
                "notice":"仅仿真公式结果或已提供的精确事实，不代表正式业务值；计量单位及数据源未确认。"}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--specification-id",required=True)
    parser.add_argument("--fixture",required=True,type=Path)
    parser.add_argument("--plan-only",action="store_true")
    parser.add_argument("--simulate-pending",action="store_true")
    args=parser.parse_args()
    facts=SimulationFacts(load_json(args.fixture))
    planner=CalculationPlanner()
    result=(planner.plan(args.specification_id,facts.context) if args.plan_only else
            CalculationExecutor(planner).calculate(args.specification_id,facts.context,facts,
                                                   simulate_pending=args.simulate_pending))
    print(json.dumps(result,ensure_ascii=False,indent=2,default=lambda v:format(v,"f") if isinstance(v,Decimal) else str(v)))
    if result["status"] not in ("REQUIRES_FACTS","FORMULA_SIMULATION_COMPLETED","FACT_SIMULATION_COMPLETED"):
        raise SystemExit(2)


if __name__=="__main__":
    main()



