"""Resolve explicitly mapped simulation inputs and execute configured derived items."""
from __future__ import annotations

from .expression_engine import ExpressionEngine
from .scoring import EvaluationError, _decimal

# Raw input contract time roles; not a business-item or data-input identifier.
ROLE_FIELDS = {"PERIOD_BEGIN": "opening", "PERIOD_END": "closing"}


class DerivedEvaluator:
    def __init__(self, derived_items, binding_config, data_inputs, dataset_id, expected_items):
        self.engine = ExpressionEngine()
        self.definitions = {}
        self.bindings = {}
        if (binding_config.get("schema_version") != "1.0"
                or binding_config.get("scope") != "SIMULATION_ONLY"
                or binding_config.get("dataset_id") != dataset_id):
            raise EvaluationError("派生项仿真绑定版本、范围或数据集不匹配")
        if not isinstance(derived_items, dict) or set(derived_items) - set(expected_items):
            raise EvaluationError("派生项定义未纳入评价方案")
        defined_inputs = {i["dataInputId"] for i in data_inputs["dataInputs"]}
        rows = binding_config.get("bindings")
        if not isinstance(rows, list):
            raise EvaluationError("派生项绑定必须为数组")
        for b in rows:
            if not isinstance(b, dict) or set(b) != {
                    "item_id", "data_input_ref", "time_role", "row_field"}:
                raise EvaluationError("派生项数据绑定结构无效")
            item, ref, role, field = (b[k] for k in (
                "item_id", "data_input_ref", "time_role", "row_field"))
            if (not all(isinstance(v, str) and v for v in (item, ref, role, field))
                    or item not in derived_items or ref not in defined_inputs
                    or ROLE_FIELDS.get(role) != field):
                raise EvaluationError("派生项绑定的项目、基础输入、时间角色或字段无效")
            target = self.bindings.setdefault(item, {})
            if (ref, role) in target:
                raise EvaluationError("派生项基础输入绑定重复")
            target[(ref, role)] = field
        for item, definition in derived_items.items():
            if (not isinstance(definition, dict) or definition.get("item_id") != item
                    or definition.get("item_type") != "EVALUATION_DERIVED_METRIC"):
                raise EvaluationError("派生项定义或类型无效")
            expression = definition.get("calculation")
            refs = self.engine.references(expression)
            if set(self.bindings.get(item, {})) != refs:
                raise EvaluationError(f"{item}: 派生项表达式与仿真数据绑定不一致")
            primary = definition.get("source_data_input_ref")
            if primary is not None and primary not in {ref for ref, _ in refs}:
                raise EvaluationError(f"{item}: 主要基础输入未被表达式引用")
            self.definitions[item] = definition

    def is_derived(self, item):
        return item in self.definitions

    def calculate(self, row):
        if row.item_id not in self.definitions:
            raise EvaluationError("未知评价派生项")
        if row.actual is not None:
            raise EvaluationError(f"{row.item_id}: 派生项须按配置计算，不接受直接实际值")
        definition = self.definitions[row.item_id]
        bindings = self.bindings.get(row.item_id, {})
        inputs = {}
        def resolve(ref, role):
            field = bindings[(ref, role)]
            value = _decimal(getattr(row, field), f"{ref}/{role}")
            inputs[(ref, role)] = (field, value)
            return value
        value = self.engine.evaluate(definition["calculation"], resolve)
        # Preserve the old DI_012 opening/closing trace dynamically, with no special DI ID.
        input_trace = {}
        for (ref, role), (field, v) in inputs.items():
            fields = input_trace.setdefault(ref, {})
            if field in fields and fields[field] != v:
                raise EvaluationError("基础输入证据冲突")
            fields[field] = v
        trace = {
            "item_id": row.item_id, "scope": "SIMULATION_ONLY",
            "readiness": definition.get("readiness"),
            "expression": definition["calculation"],
            "operands": [{"data_input_ref": ref, "time_role": role,
                          "row_field": field, "value": v}
                         for (ref, role), (field, v) in inputs.items()],
            "result": value,
        }
        return value, trace, input_trace

