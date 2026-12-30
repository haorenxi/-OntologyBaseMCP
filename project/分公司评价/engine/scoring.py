"""Config-driven scoring engine for branch performance evaluation V1.0.

Input contract:
{
  "branches": [
    {
      "branch_id": "BRANCH_001",
      "branch_name": "模拟分公司A",
      "values": {
        "IND_052": {"actual": 1200000000, "target": 1000000000},
        ...
      },
      "participation": {"IND_078": false}
    }
  ]
}

IND_078 participation must be explicitly supplied after the approved business-rule
decision. Missing participation is an error; the engine never guesses.
"""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


class EvaluationError(ValueError):
    """Raised when evaluation input or configuration is invalid."""


def _decimal(value: Any, label: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise EvaluationError(f"{label} 缺失或类型无效")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise EvaluationError(f"{label} 不是有效数值: {value!r}")
    if not result.is_finite():
        raise EvaluationError(f"{label} 必须是有限数值")
    return result


def load_json(path: str | Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def score_policy(scoring_config: dict) -> dict:
    """Only supported, explicitly declared arithmetic; never evaluate free text."""
    c = scoring_config
    bounds = c.get("score_bounds", {})
    minimum = _decimal(bounds.get("minimum"), "score_bounds.minimum")
    maximum = _decimal(bounds.get("maximum"), "score_bounds.maximum")
    target_score = _decimal(c.get("target_score"), "target_score")
    factor = _decimal(c.get("final_conversion", {}).get("factor"), "final_conversion.factor")
    if not (0 <= minimum <= target_score <= maximum and target_score > 0 and 0 < factor <= 1):
        raise EvaluationError("评分边界、目标基准或折算系数无效")
    def fmt(x): return format(x.normalize(), "f")
    clip = f"max({fmt(minimum)}, min(completion_rate * {fmt(target_score)}, {fmt(maximum)}))"
    expected = {
        "completion_rate_formula": "actual_value / target_value",
        "indicator_score_formula": "max(score_minimum, min(completion_rate * target_score, score_maximum))",
    }
    for field, formula in expected.items():
        if c.get(field) != formula:
            raise EvaluationError(f"{field} 与受支持的实际计算规则不一致")
    if (c.get("final_conversion", {}).get("formula") != "overall_specialized_score * conversion_factor"
            or c.get("group_aggregation", {}).get("formula") != "sum(indicator_score * normalized_within_group_weight)"
            or c.get("overall_aggregation", {}).get("formula") != "sum(group_score * group_weight)"
            or c.get("group_aggregation", {}).get("normalize_dynamic_weights") is not True):
        raise EvaluationError("聚合或折算公式与实际计算规则不一致")
    if (c.get("negative_actual_value", {}).get("handling") != "preserve_signed_value_then_apply_formula"
            or c.get("negative_actual_value", {}).get("absolute_value_conversion") is not False
            or c.get("zero_target", {}).get("handling") != "raise_validation_error"
            or c.get("negative_target", {}).get("handling") != "raise_validation_error"
            or any(c.get("missing_data", {}).get(k) != "raise_validation_error" for k in ("actual_value","target_value"))
            or c.get("participation", {}).get("conditional_indicator") != "execute_approved_business_rule_before_scoring"
            or c.get("participation", {}).get("excluded_indicator") != "omit_from_group_and_renormalize_remaining_weights"):
        raise EvaluationError("配置包含尚未支持的业务处理规则")
    rounding = c.get("rounding", {})
    places = rounding.get("display_decimal_places")
    if (rounding.get("retain_precision_during_calculation") is not True
            or rounding.get("round_only_for_display") is not True
            or type(places) is not int or not 0 <= places <= 8):
        raise EvaluationError("舍入配置无效或尚未支持")
    return dict(minimum=minimum, maximum=maximum, target_score=target_score,
                factor=factor, display_decimal_places=places, scoring_formula=clip,
                overall_formula=f"sum(group_score * group_weight) * {fmt(factor)}")


def validate_config(groups_config: dict, scoring_config: dict) -> None:
    score_policy(scoring_config)
    groups=groups_config.get("groups")
    if not isinstance(groups,list) or not groups:
        raise EvaluationError("评价组必须为非空数组")
    if "overall" in groups_config or "special_cases" in groups_config:
        raise EvaluationError("旧版重复评价配置不再受支持，请迁移 overall / special_cases")
    expected=_decimal(scoring_config["overall_aggregation"].get("group_weights_must_sum_to"),"group_weights_must_sum_to")
    if expected != 1:
        raise EvaluationError("评价组权重合计必须为1")
    group_ids,item_ids=set(),set()
    total=Decimal(0)
    for group in groups:
        gid=group.get("group_id")
        if not isinstance(gid,str) or not gid or gid in group_ids:
            raise EvaluationError("评价组ID缺失或重复")
        group_ids.add(gid)
        gw=_decimal(group.get("group_weight"), f"{gid}.group_weight")
        if gw<0 or gw>1: raise EvaluationError(f"{gid}: 组权重无效")
        total+=gw
        aggregation=group.get("aggregation")
        if aggregation not in ("weighted_average","dynamic_equal_weight"):
            raise EvaluationError(f"{gid}: 不支持的聚合方式")
        items=group.get("indicators")
        if not isinstance(items,list) or not items: raise EvaluationError(f"{gid}: 评价项目为空")
        weights=[]
        for item in items:
            iid=item.get("indicator_id")
            if not isinstance(iid,str) or not iid or iid in item_ids:
                raise EvaluationError("评价项目ID缺失或重复")
            item_ids.add(iid)
            participation=item.get("participation","required")
            if participation not in ("required","dynamic_equal","business_rule_conditional"):
                raise EvaluationError(f"{iid}: 不支持的参与方式")
            w=item.get("within_group_weight")
            if aggregation=="dynamic_equal_weight":
                if w is not None: raise EvaluationError(f"{iid}: 动态等权不得配置固定权重")
            else:
                if participation=="dynamic_equal": raise EvaluationError(f"{iid}: 参与方式与聚合配置冲突")
                weight=_decimal(w,f"{iid}.within_group_weight")
                if weight<0 or weight>1: raise EvaluationError(f"{iid}: 组内权重无效")
                weights.append(weight)
        if weights and sum(weights,Decimal(0))!=1:
            raise EvaluationError(f"{gid}: 固定组内权重必须合计为1")
    if total!=expected: raise EvaluationError("评价组权重合计不等于1")


def _score_indicator(actual: Any, target: Any, indicator_id: str,
                     scoring_config: dict) -> dict:
    p=score_policy(scoring_config)
    actual_d=_decimal(actual,f"{indicator_id}.actual")
    target_d=_decimal(target,f"{indicator_id}.target")
    if target_d<=0: raise EvaluationError(f"{indicator_id}: 目标值非正，需先确认专项评分规则")
    completion=actual_d/target_d
    raw_score=completion*p["target_score"]
    score=max(p["minimum"],min(raw_score,p["maximum"]))
    return {"actual_value":actual_d,"target_value":target_d,"completion_rate":completion,
            "indicator_score":score,"score_cap_applied":raw_score>p["maximum"],
            "floor_applied":raw_score<p["minimum"],
            "calculation_formula":p["scoring_formula"].replace("completion_rate","actual_value / target_value")}


def evaluate_branch(branch: dict, groups_config: dict,
                    scoring_config: dict) -> dict:
    validate_config(groups_config, scoring_config)
    policy = score_policy(scoring_config)
    branch_id = branch.get("branch_id")
    branch_name = branch.get("branch_name", branch_id)
    values = branch.get("values", {})
    participation = branch.get("participation", {})

    if not branch_id:
        raise EvaluationError("每家分公司必须提供 branch_id")

    group_results = []
    indicator_results = []
    overall_score = Decimal("0")

    for group in groups_config["groups"]:
        gid = group["group_id"]
        gweight = _decimal(group["group_weight"], f"{gid}.group_weight")
        active = []

        for item in group["indicators"]:
            iid = item["indicator_id"]
            participation_type = item.get("participation", "required")

            if participation_type == "business_rule_conditional":
                if iid not in participation or not isinstance(participation[iid], bool):
                    raise EvaluationError(
                        f"{branch_id}: {iid} 必须提供布尔型参与判断；"
                        "需先执行/确认对应BusinessRule"
                    )
                included = participation[iid]
            else:
                included = True

            if not included:
                indicator_results.append({
                    "branch_id": branch_id,
                    "group_id": gid,
                    "indicator_id": iid,
                    "indicator_name": item["indicator_name"],
                    "participates": False,
                    "exclusion_reason": "BusinessRule判定不参与；不计零分，从组内剔除"
                })
                continue

            if iid not in values:
                raise EvaluationError(f"{branch_id}: 缺少指标 {iid} 的 actual/target 数据")
            v = values[iid]
            scored = _score_indicator(
                v.get("actual"), v.get("target"), iid, scoring_config
            )

            configured_weight = item.get("within_group_weight")
            active.append((item, scored, configured_weight))

        if not active:
            raise EvaluationError(f"{branch_id}: {gid} 没有可参与评分的指标")

        # Fixed within-group weights are retained for fixed groups.
        # EG_08 uses dynamic equal weights across participating indicators.
        if group.get("aggregation") == "dynamic_equal_weight":
            normalized_weights = [Decimal("1") / Decimal(len(active))] * len(active)
        else:
            raw_weights = [
                _decimal(w, f"{gid} within_group_weight")
                for _, _, w in active
            ]
            weight_sum = sum(raw_weights, Decimal("0"))
            if weight_sum <= 0:
                raise EvaluationError(f"{gid}: 组内权重合计必须大于0")
            normalized_weights = [w / weight_sum for w in raw_weights]

        group_score = Decimal("0")
        group_indicator_rows = []
        for (item, scored, _), within_weight in zip(active, normalized_weights):
            weighted = scored["indicator_score"] * within_weight
            group_score += weighted
            row = {
                "branch_id": branch_id,
                "group_id": gid,
                "group_name": group["group_name"],
                "indicator_id": item["indicator_id"],
                "indicator_name": item["indicator_name"],
                "participates": True,
                **scored,
                "within_group_weight": within_weight,
                "weighted_group_score": weighted
            }
            indicator_results.append(row)
            group_indicator_rows.append(row)

        contribution = group_score * gweight
        overall_score += contribution
        group_results.append({
            "group_id": gid,
            "group_name": group["group_name"],
            "group_weight": gweight,
            "group_score": group_score,
            "weighted_contribution": contribution,
            "participating_indicator_count": len(active),
            "indicators": group_indicator_rows
        })

    factor = policy["factor"]
    final_score = overall_score * factor
    baseline = policy["target_score"] * factor
    evidence = {}
    groups_evidence = {}
    for g in group_results:
        groups_evidence[g["group_id"]] = g["weighted_contribution"] * factor
        for row in g["indicators"]:
            weight = row["within_group_weight"] * g["group_weight"]
            delta = (row["indicator_score"] - policy["target_score"]) * weight * factor
            evidence[row["indicator_id"]] = dict(effective_weight=weight,
                final_contribution=row["indicator_score"] * weight * factor,
                shortfall=max(Decimal(0),-delta), surplus=max(Decimal(0),delta))
    total_loss=sum((i["shortfall"] for i in evidence.values()),Decimal(0))
    total_gain=sum((i["surplus"] for i in evidence.values()),Decimal(0))
    for i in evidence.values():
        i["shortfall_share"] = i["shortfall"]/total_loss if total_loss else None
    residual=final_score-(baseline-total_loss+total_gain)
    contribution_residual=final_score-sum((i["final_contribution"] for i in evidence.values()),Decimal(0))
    if abs(residual)>Decimal("1e-24") or abs(contribution_residual)>Decimal("1e-24"):
        raise EvaluationError("评价结果与分项证据不一致")
    calculation_basis={
        "completionRate":scoring_config["completion_rate_formula"],
        "indicatorScore":policy["scoring_formula"],
        "groupScore":scoring_config["group_aggregation"]["formula"],
        "specializedScore":scoring_config["overall_aggregation"]["formula"],
        "finalScore":policy["overall_formula"],
        "finalContribution":"indicator_score * effective_weight * conversion_factor",
        "shortfall":"max(0, target_score - indicator_score) * effective_weight * conversion_factor",
        "surplus":"max(0, indicator_score - target_score) * effective_weight * conversion_factor",
        "shortfallShare":"shortfall / total_weighted_shortfall (undefined when total is zero)",
    }

    return {
        "branch_id": branch_id,
        "branch_name": branch_name,
        "evaluation_period": groups_config.get("evaluation_period"),
        "specialized_evaluation_score": overall_score,
        "conversion_factor": factor,
        "final_score": final_score,
        "group_results": group_results,
        "indicator_results": indicator_results,
        "score_evidence": {"policy":policy,"calculation_basis":calculation_basis,
            "items":evidence,"group_final_contributions":groups_evidence,
            "breakdown":{"baseline_final_score":baseline,"total_weighted_shortfall":total_loss,
                "total_weighted_surplus":total_gain,"final_score":final_score,
                "max_final_score":policy["maximum"]*factor,"reconciliation_residual":residual,
                "contribution_residual":contribution_residual}},
        "trace_summary": {
            "group_weight_sum": sum(
                (_decimal(g["group_weight"], "group_weight") for g in groups_config["groups"]),
                Decimal("0")
            ),
            "scoring_formula": policy["scoring_formula"],
            "overall_formula": policy["overall_formula"],
            "conditional_participation": participation
        }
    }


def evaluate_all(input_data: dict, groups_config: dict,
                 scoring_config: dict) -> dict:
    validate_config(groups_config, scoring_config)
    branches = input_data.get("branches")
    if not isinstance(branches, list) or not branches:
        raise EvaluationError("输入文件必须包含非空 branches 数组")

    results = [
        evaluate_branch(b, groups_config, scoring_config)
        for b in branches
    ]
    return {
        "schema_version": "1.0.0",
        "evaluation_period": groups_config["evaluation_period"],
        "branch_results": results
    }


def _json_default(value: Any):
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def run_from_files(config_dir: str | Path, input_path: str | Path,
                   output_path: str | Path) -> dict:
    config_dir = Path(config_dir)
    groups = load_json(config_dir / "evaluation_groups.json")
    scoring = load_json(config_dir / "scoring_rules.json")
    input_data = load_json(input_path)
    result = evaluate_all(input_data, groups, scoring)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=_json_default)
    return result
