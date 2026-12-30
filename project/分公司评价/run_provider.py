"""A4 demo: reuse the existing scoring engine with a read-only DataProvider."""
from __future__ import annotations

import argparse
import json
import os
from getpass import getpass
from pathlib import Path

from engine.data_provider import CSVProvider, TiDBAPIProvider
from engine.derived_evaluation import DerivedEvaluator
from engine.scoring import EvaluationError, _decimal, _json_default, evaluate_all, load_json, validate_config

BASE = Path(__file__).resolve().parent


def resolve_participation(groups, rules, year):
    """Only the currently supported discontinued-in-year effect is executable."""
    catalog = {r["ruleId"]: r for r in rules["rules"]}
    if len(catalog)!=len(rules["rules"]):
        raise EvaluationError("业务规则ID重复")
    decisions={}
    for group in groups["groups"]:
        for item in group["indicators"]:
            if item.get("participation")!="business_rule_conditional":
                continue
            iid=item["indicator_id"]
            rule=catalog.get(item.get("participation_rule_id"))
            if (not rule or rule.get("indicatorId")!=iid
                    or rule.get("ruleEffect")!=f"INDICATOR_DISCONTINUED_IN_{year}"
                    or rule.get("ruleStatus") not in ("PENDING_BUSINESS_CONFIRMATION","CONFIRMED")):
                raise EvaluationError(f"{iid}: 未找到相容且受支持的参与规则")
            decisions[iid]=dict(rule_id=rule["ruleId"],rule_status=rule["ruleStatus"],
                participates=False, reason=rule["ruleContent"], scope="SIMULATION_ONLY")
    return decisions


def evaluate_from_provider(provider, dataset_id, evaluation_year, branch_ids,
                           *, simulate_pending=False, groups=None, scoring=None):
    if groups is None: groups=load_json(BASE/"config/evaluation_groups.json")
    if scoring is None: scoring=load_json(BASE/"config/scoring_rules.json")
    validate_config(groups,scoring)
    rules=load_json(BASE.parent/"指标/指标业务语义与规则/business_rules.json")
    if evaluation_year != groups["evaluation_period"]:
        raise EvaluationError("年度与评价方案不匹配")
    if simulate_pending is not True:
        raise EvaluationError("仅允许仿真评价；请显式指定 --simulate-pending-rule")
    if not dataset_id or not branch_ids or len(set(branch_ids)) != len(branch_ids):
        raise EvaluationError("数据集或机构列表无效")
    decisions=resolve_participation(groups,rules,evaluation_year)
    participation={iid:d["participates"] for iid,d in decisions.items()}
    expected={i["indicator_id"] for g in groups["groups"] for i in g["indicators"]}
    excluded={iid for iid, included in participation.items() if not included}
    derived=DerivedEvaluator(groups.get("evaluation_derived_items", {}),
        load_json(BASE/"config/evaluation_input_bindings.json"),
        load_json(BASE.parent/"本体/计算定义/calculation_data_inputs.json"),
        dataset_id,expected)
    branches = {}
    for branch_id in branch_ids:
        rows = provider.get_branch_inputs(dataset_id, evaluation_year, branch_id)
        if not rows:
            raise EvaluationError(f"{branch_id}: 未返回评价数据")
        branch = dict(branch_id=branch_id, branch_name=rows[0].branch_name,
                      values={}, participation=participation.copy(),
                      derived_calculations=[], derived_inputs={})
        seen=set()
        for row in rows:
            if (row.dataset_id != dataset_id or row.evaluation_year != evaluation_year
                    or row.branch_id != branch_id or not row.branch_name
                    or row.branch_name != branch["branch_name"]
                    or row.item_id not in expected or row.item_id in seen):
                raise EvaluationError(f"{branch_id}: 返回记录的标识、机构或项目无效/重复")
            seen.add(row.item_id)
            if row.item_id in excluded:
                continue
            target = _decimal(row.target, f"{row.item_id}.target")
            if derived.is_derived(row.item_id):
                actual, trace, inputs = derived.calculate(row)
                branch["derived_calculations"].append(trace)
                for ref, fields in inputs.items():
                    target_fields = branch["derived_inputs"].setdefault(ref, {})
                    for field, value in fields.items():
                        if field in target_fields and target_fields[field] != value:
                            raise EvaluationError("同一基础输入的仿真证据冲突")
                        target_fields[field] = value
            else:
                actual = _decimal(row.actual, f"{row.item_id}.actual")
            branch["values"][row.item_id] = dict(actual=actual, target=target)
        missing = expected - excluded - set(branch["values"])
        if missing:
            raise EvaluationError(f"{branch_id}: 缺少原始评价输入 {sorted(missing)}")
        branches[branch_id] = branch
    result = evaluate_all({"branches": list(branches.values())}, groups, scoring)
    for r in result["branch_results"]:
        evaluated_branch = branches[r["branch_id"]]
        r["trace_summary"].update(evaluated_branch["derived_inputs"])
        r["trace_summary"].update(
            participation_decisions=decisions,
            derived_calculations=evaluated_branch["derived_calculations"],
            data_provider=provider.source_name, dataset_id=dataset_id,
            simulation_only=True)
        if len(decisions)==1:
            decision=next(iter(decisions.values()))
            r["trace_summary"].update(participation_rule=decision["rule_id"],rule_status=decision["rule_status"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=["csv", "tidb"], required=True)
    parser.add_argument("--dataset-id", default=load_json(BASE/"config/evaluation_input_bindings.json")["dataset_id"])
    parser.add_argument("--year", type=int, default=load_json(BASE/"config/evaluation_groups.json")["evaluation_period"])
    parser.add_argument("--branch", nargs="+", required=True)
    parser.add_argument("--input", type=Path, default=BASE / "模拟经营数据.csv")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--simulate-pending-rule", action="store_true")
    args = parser.parse_args()
    try:
        if not args.simulate_pending_rule:
            raise EvaluationError("请显式指定 --simulate-pending-rule")
        if args.provider == "csv":
            provider = CSVProvider(args.input, load_json(BASE/"config/evaluation_input_bindings.json")["dataset_id"])
        else:
            provider = TiDBAPIProvider(
                os.environ.get("TIDB_API_URL") or input("Endpoint URL: ").strip(),
                os.environ.get("TIDB_PUBLIC_KEY") or getpass("Public Key: "),
                os.environ.get("TIDB_PRIVATE_KEY") or getpass("Private Key: "))
        result = evaluate_from_provider(
            provider, args.dataset_id, args.year, args.branch,
            simulate_pending=args.simulate_pending_rule)
        if args.output:
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2,
                                   default=_json_default), encoding="utf-8")
        for r in result["branch_results"]:
            places=r["score_evidence"]["policy"]["display_decimal_places"]
            print(f"{r['branch_name']} {r['specialized_evaluation_score']:.{places}f} {r['final_score']:.{places}f}")
        print(f"SIMULATION ONLY | provider={provider.source_name} | dataset={args.dataset_id}")
    except (EvaluationError, OSError, KeyError, ValueError) as exc:
        parser.exit(1, f"评价失败：{exc}\n")


if __name__ == "__main__":
    main()

