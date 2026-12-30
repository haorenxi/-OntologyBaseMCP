"""Generic specification calculation using TiDB facts, simulation-only; no MCP registration."""
from __future__ import annotations

import argparse
import json
from decimal import Decimal

from spec_calculation import CalculationContext, CalculationExecutor, CalculationPlanner, EvaluationError
from tidb_facts import TiDBFacts, TiDBFactsConfig

SUCCESS = frozenset(("FORMULA_SIMULATION_COMPLETED", "FACT_SIMULATION_COMPLETED"))


def execute(executor, facts, specification_id, context, *, simulate_pending=False,
            validated_plan=None, checkpoint=None):
    """Reuse the existing planner/executor; no indicator-specific logic or fallback."""
    before = len(facts.diagnostics)
    options = {'simulate_pending': simulate_pending}
    if validated_plan is not None:
        options['validated_plan'] = validated_plan
    if checkpoint is not None:
        options['checkpoint'] = checkpoint
    result = executor.calculate(specification_id, context, facts, **options)
    result["fact_diagnostics"] = list(facts.diagnostics[before:])
    result["fact_evidence"] = []
    if result["status"] in SUCCESS:
        # The API returns a batch. Only expose exact leaf inputs used by the plan,
        # not unrelated indicators that happened to be fetched in the same context.
        expected = set()
        for step in result["plan"]["steps"]:
            sid = step["specification_id"]
            if step.get("kind") == "SPECIFICATION_FACT":
                expected.add(("specification", (sid,)))
            for inp in step["data_inputs"]:
                expected.add(("data_input", (sid, step["expression_id"],
                                             inp["node_id"], inp["data_input_id"])))
        actual = set()
        for kind, rows in facts.evidence().items():
            for record in rows:
                key = (kind, tuple(record["identity"]))
                if key in expected:
                    result["fact_evidence"].append({"fact_type":kind, **record})
                    actual.add(key)
        if actual != expected:
            # Never release a successful calculation lacking its precise provenance.
            result.update(status="FACT_EVIDENCE_INCOMPLETE", value=None, execution_trace=[])
            result["fact_evidence"] = []
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("dataset-id", "organization-id", "organization-level", "period-type",
                 "period-key", "specification-id"):
        parser.add_argument("--" + name, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan-only", action="store_true")
    mode.add_argument("--simulate-pending", action="store_true")
    args = parser.parse_args()
    context = CalculationContext(args.dataset_id, args.organization_id,
                                 args.organization_level,args.period_type,args.period_key)
    try:
        planner = CalculationPlanner()
        if args.plan_only:
            result = planner.plan(args.specification_id, context)
        else:
            facts = TiDBFacts(TiDBFactsConfig.from_env(), context)
            result = execute(CalculationExecutor(planner), facts, args.specification_id,
                             context, simulate_pending=args.simulate_pending)
        print(json.dumps(result, ensure_ascii=False, indent=2,
                         default=lambda x: format(x,"f") if isinstance(x,Decimal) else str(x)))
        if result["status"] not in SUCCESS | {"REQUIRES_FACTS"}:
            return 2
        return 0
    except EvaluationError as e:
        print(json.dumps({"status":"REJECTED","message":str(e)},ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

